"""
The one-device Android test pipeline.

Each step is an async function with the signature:

    async def step(ctx: PipelineContext) -> StepResult

The bot walks PIPELINE in order and reports progress after every step.
"""

import asyncio
import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)


@dataclass
class StepResult:
    success: bool
    message: str
    continue_pipeline: bool = True
    attachment: str | None = None


@dataclass
class PipelineContext:
    """Shared state passed to every step."""

    serial: str
    avd_name: str
    apk_path: str
    app_package: str
    app_activity: str
    boot_timeout: int = 1800
    screenshot_dir: str = "/tmp"
    adb_timeout: int = 120
    emulator_accel: str = "auto"  # auto, on, or off
    emulator_gpu: str = "swiftshader_indirect"
    use_snapshot: bool = True
    stop_requested: asyncio.Event | None = None
    progress: Callable[[str], Awaitable[None]] | None = None


EMULATOR_LOG_PATH = os.environ.get("EMULATOR_LOG_PATH", "/tmp/emulator.log")
EMULATOR_PID_PATH = os.environ.get("EMULATOR_PID_PATH", "/tmp/emulator.pid")
SNAPSHOT_NAME = "boot_ready"


def _run_command(
    args: list[str],
    *,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run a command with a timeout and predictable text output."""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _format_elapsed(seconds: int) -> str:
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _read_pid() -> int | None:
    try:
        with open(EMULATOR_PID_PATH) as f:
            pid = int(f.read().strip())
        return pid if pid > 0 else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def _pid_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _find_emulator_pids(avd_name: str) -> list[int]:
    """Find only emulator processes whose -avd argument matches this AVD."""
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().decode(errors="replace").split("\0")
        except (FileNotFoundError, PermissionError, OSError):
            continue

        if not args or not args[0].endswith("/emulator"):
            continue
        try:
            avd_index = args.index("-avd")
        except ValueError:
            continue
        if avd_index + 1 < len(args) and args[avd_index + 1] == avd_name:
            pids.append(pid)
    return pids


def _remove_pid_file() -> None:
    try:
        os.remove(EMULATOR_PID_PATH)
    except FileNotFoundError:
        pass


def _terminate_emulator(avd_name: str, grace_seconds: int = 10) -> None:
    """Stop only this AVD and its process group."""
    pids = set(_find_emulator_pids(avd_name))
    recorded_pid = _read_pid()
    if recorded_pid and _pid_is_alive(recorded_pid):
        pids.add(recorded_pid)

    for pid in pids:
        try:
            if pid == recorded_pid:
                # Only the process launched by this service is guaranteed to
                # have its own process group.
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline and any(_pid_is_alive(pid) for pid in pids):
        time.sleep(0.25)

    for pid in pids:
        if _pid_is_alive(pid):
            try:
                if pid == recorded_pid:
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    _remove_pid_file()


def _adb_devices(timeout: int = 10) -> dict[str, str]:
    """Return {serial: state} from adb devices."""
    result = _run_command(["adb", "devices"], timeout=timeout)
    devices: dict[str, str] = {}
    if result.returncode != 0:
        return devices
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2:
            devices[fields[0]] = fields[1]
    return devices


def _cleanup_stale_emulator_state(avd_name: str) -> None:
    """
    Remove a previous emulator process and stale locks without using a broad
    pkill pattern that could terminate an unrelated emulator.
    """
    _terminate_emulator(avd_name)
    try:
        _run_command(["adb", "kill-server"], timeout=15)
    except subprocess.TimeoutExpired:
        logger.warning("adb kill-server timed out; continuing with a fresh server.")

    avd_dir = os.path.expanduser(f"~/.android/avd/{avd_name}.avd")
    if os.path.isdir(avd_dir):
        for fname in os.listdir(avd_dir):
            if "lock" in fname.lower():
                try:
                    os.remove(os.path.join(avd_dir, fname))
                    logger.info("Removed stale lock file: %s", fname)
                except OSError as exc:
                    logger.warning("Could not remove lock file %s: %s", fname, exc)


def _snapshot_exists(avd_name: str) -> bool:
    snapshot_dir = os.path.expanduser(
        f"~/.android/avd/{avd_name}.avd/snapshots/{SNAPSHOT_NAME}"
    )
    return os.path.isdir(snapshot_dir)


async def step_start_emulator(ctx: PipelineContext) -> StepResult:
    try:
        devices = await asyncio.to_thread(_adb_devices)
    except subprocess.TimeoutExpired:
        devices = {}

    if devices.get(ctx.serial) == "device":
        try:
            boot_check = await asyncio.to_thread(
                _run_command,
                ["adb", "-s", ctx.serial, "shell", "getprop", "sys.boot_completed"],
                timeout=15,
            )
            if boot_check.stdout.strip() == "1":
                return StepResult(True, "Emulator already running and booted.")
        except subprocess.TimeoutExpired:
            logger.warning("Existing emulator did not answer getprop; restarting it.")
        logger.warning("Device %s is present but not booted; restarting clean.", ctx.serial)

    await asyncio.to_thread(_cleanup_stale_emulator_state, ctx.avd_name)

    has_snapshot = ctx.use_snapshot and await asyncio.to_thread(
        _snapshot_exists, ctx.avd_name
    )
    logger.info(
        "Starting emulator AVD '%s' (%s)...",
        ctx.avd_name,
        f"resuming from '{SNAPSHOT_NAME}' snapshot" if has_snapshot else "cold boot",
    )

    accel = ctx.emulator_accel.lower()
    if accel == "auto":
        accel = "on" if os.path.exists("/dev/kvm") else "off"
    if accel not in {"on", "off"}:
        return StepResult(
            False,
            f"Invalid EMULATOR_ACCEL value '{ctx.emulator_accel}'. Use auto, on, or off.",
            continue_pipeline=False,
        )

    launch_args = [
        "emulator",
        "-avd",
        ctx.avd_name,
        "-no-window",
        "-no-audio",
        "-no-boot-anim",
        "-gpu",
        ctx.emulator_gpu,
        "-accel",
        accel,
        # The test does not need telephony and this avoids modem socket issues
        # in some Docker network configurations.
        "-feature",
        "-ModemSimulator",
        "-verbose",
        "-show-kernel",
        # Snapshots are saved explicitly after a verified boot. Avoid an
        # automatic quickboot snapshot containing half-finished test state.
        "-no-snapshot-save",
    ]
    if has_snapshot:
        launch_args += ["-snapshot", SNAPSHOT_NAME]

    log_file = open(EMULATOR_LOG_PATH, "w")
    try:
        process = subprocess.Popen(
            launch_args,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()

    with open(EMULATOR_PID_PATH, "w") as f:
        f.write(str(process.pid))

    if has_snapshot:
        return StepResult(
            True,
            f"Emulator resuming from saved '{SNAPSHOT_NAME}' snapshot with acceleration={accel}.",
        )
    return StepResult(
        True,
        f"Emulator cold-booting with acceleration={accel}. "
        "The first Play Store boot can be very slow without KVM; a snapshot "
        "will be saved after a successful boot.",
    )


def _tail_emulator_log(lines: int = 30) -> str:
    try:
        with open(EMULATOR_LOG_PATH) as f:
            content = f.readlines()
        tail = "".join(content[-lines:]).strip()
        return tail if tail else "(emulator log is empty)"
    except FileNotFoundError:
        return "(no emulator log found)"
    except Exception as exc:
        return f"(could not read emulator log: {exc})"


async def step_wait_for_boot(ctx: PipelineContext) -> StepResult:
    elapsed, interval, last_heartbeat = 0, 5, 0
    device_state = "not present"

    while elapsed < ctx.boot_timeout:
        if ctx.stop_requested and ctx.stop_requested.is_set():
            return StepResult(False, "Stop requested while waiting for boot.", continue_pipeline=False)

        if not _pid_is_alive(_read_pid()):
            return StepResult(
                False,
                "Emulator process exited before boot completed. "
                f"Log tail:\n{_tail_emulator_log()}",
                continue_pipeline=False,
            )

        try:
            devices = await asyncio.to_thread(_adb_devices)
            device_state = devices.get(ctx.serial, "not present")
        except subprocess.TimeoutExpired:
            devices = {}
            device_state = "adb timeout"

        if device_state == "device":
            try:
                result = await asyncio.to_thread(
                    _run_command,
                    ["adb", "-s", ctx.serial, "shell", "getprop", "sys.boot_completed"],
                    timeout=15,
                )
                if result.stdout.strip() == "1":
                    return StepResult(True, f"Device finished booting after {elapsed}s.")
            except subprocess.TimeoutExpired:
                device_state = "device, getprop timeout"

        if elapsed - last_heartbeat >= 60:
            load1, load5, load15 = os.getloadavg()
            logger.info(
                "Still waiting for boot (%ss/%ss; ADB state: %s). "
                "Host load avg: %.2f, %.2f, %.2f",
                elapsed,
                ctx.boot_timeout,
                device_state,
                load1,
                load5,
                load15,
            )
            if ctx.progress:
                try:
                    await ctx.progress(
                        f"Still booting after {_format_elapsed(elapsed)} "
                        f"(ADB state: {device_state})."
                    )
                except Exception:
                    logger.debug("Could not send boot progress update.", exc_info=True)
            last_heartbeat = elapsed

        await asyncio.sleep(interval)
        elapsed += interval

    log_tail = _tail_emulator_log()
    stage = (
        "device to appear in adb"
        if device_state in {"not present", "adb timeout"}
        else "boot to complete"
    )
    logger.error(
        "Timed out waiting for %s after %ss. Emulator log tail:\n%s",
        stage,
        ctx.boot_timeout,
        log_tail,
    )
    return StepResult(
        False,
        f"Timed out waiting for {stage} after {ctx.boot_timeout}s. "
        f"Last ADB state: {device_state}. Emulator log tail:\n{log_tail}",
        continue_pipeline=False,
    )


async def step_save_boot_snapshot(ctx: PipelineContext) -> StepResult:
    if not ctx.use_snapshot:
        return StepResult(True, "Snapshot saving disabled.")
    if await asyncio.to_thread(_snapshot_exists, ctx.avd_name):
        return StepResult(True, f"Snapshot '{SNAPSHOT_NAME}' already exists, nothing to save.")

    logger.info("Saving boot snapshot '%s' for future fast starts...", SNAPSHOT_NAME)
    try:
        result = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "emu", "avd", "snapshot", "save", SNAPSHOT_NAME],
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        return StepResult(
            True,
            f"Snapshot save timed out; continuing without a confirmed '{SNAPSHOT_NAME}' snapshot.",
        )

    output = result.stdout + result.stderr
    if await asyncio.to_thread(_snapshot_exists, ctx.avd_name):
        return StepResult(
            True,
            f"Snapshot '{SNAPSHOT_NAME}' saved. Future runs should resume quickly.",
        )
    logger.warning("Snapshot save may have failed: %s", output.strip())
    return StepResult(
        True,
        f"Snapshot save attempted but unconfirmed: {output.strip()[:200] or 'no emulator response'}",
    )


async def step_install_apk(ctx: PipelineContext) -> StepResult:
    if not os.path.exists(ctx.apk_path):
        return StepResult(False, f"APK not found at {ctx.apk_path}", continue_pipeline=False)

    timeout = max(ctx.adb_timeout, 300)
    try:
        result = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "install", "-r", ctx.apk_path],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return StepResult(False, f"APK install timed out after {timeout}s.", continue_pipeline=False)

    output = result.stdout + result.stderr
    if result.returncode == 0 and "Success" in output:
        return StepResult(True, "APK installed successfully.")
    return StepResult(False, f"Install failed: {output.strip()}", continue_pipeline=False)


async def step_launch_app(ctx: PipelineContext) -> StepResult:
    if not ctx.app_package or not ctx.app_activity:
        return StepResult(True, "No package/activity configured, skipping launch.")

    component = f"{ctx.app_package}/{ctx.app_activity}"
    try:
        result = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "shell", "am", "start", "-n", component],
            timeout=ctx.adb_timeout,
        )
    except subprocess.TimeoutExpired:
        return StepResult(False, f"App launch timed out after {ctx.adb_timeout}s.", continue_pipeline=False)

    output = result.stdout + result.stderr
    if result.returncode != 0 or "Error" in output:
        return StepResult(False, f"Launch failed: {output.strip()}", continue_pipeline=False)
    return StepResult(True, "App launched.")


async def step_settle(ctx: PipelineContext) -> StepResult:
    for _ in range(15):
        if ctx.stop_requested and ctx.stop_requested.is_set():
            return StepResult(False, "Stop requested while settling the app.", continue_pipeline=False)
        await asyncio.sleep(1)
    return StepResult(True, "App should be settled now.")


async def step_screenshot(ctx: PipelineContext) -> StepResult:
    remote_path = "/sdcard/startup_screenshot.png"
    local_path = os.path.join(ctx.screenshot_dir, f"screenshot_{ctx.serial}.png")

    try:
        capture = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "shell", "screencap", "-p", remote_path],
            timeout=ctx.adb_timeout,
        )
    except subprocess.TimeoutExpired:
        return StepResult(False, f"Screenshot capture timed out after {ctx.adb_timeout}s.", continue_pipeline=False)
    if capture.returncode != 0:
        return StepResult(False, f"Screenshot capture failed: {capture.stderr.strip()}", continue_pipeline=False)

    try:
        pull = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "pull", remote_path, local_path],
            timeout=ctx.adb_timeout,
        )
    except subprocess.TimeoutExpired:
        return StepResult(False, f"Screenshot download timed out after {ctx.adb_timeout}s.", continue_pipeline=False)
    if pull.returncode != 0 or not os.path.exists(local_path):
        return StepResult(False, f"Screenshot pull failed: {pull.stderr.strip()}", continue_pipeline=False)

    return StepResult(True, "Screenshot captured.", attachment=local_path)


async def step_stop_device(ctx: PipelineContext) -> StepResult:
    output = ""
    try:
        result = await asyncio.to_thread(
            _run_command,
            ["adb", "-s", ctx.serial, "emu", "kill"],
            timeout=15,
        )
        output = (result.stdout + result.stderr).strip()
    except subprocess.TimeoutExpired:
        output = "ADB stop timed out"

    await asyncio.to_thread(_terminate_emulator, ctx.avd_name)
    try:
        await asyncio.to_thread(_run_command, ["adb", "kill-server"], timeout=15)
    except subprocess.TimeoutExpired:
        output += "; adb kill-server timed out"

    suffix = f" ({output[:160]})" if output else ""
    return StepResult(True, f"Device stopped and emulator process cleaned up.{suffix}")


PIPELINE = [
    ("Start device", step_start_emulator),
    ("Wait for boot", step_wait_for_boot),
    ("Save boot snapshot", step_save_boot_snapshot),
    ("Install app", step_install_apk),
    ("Launch app", step_launch_app),
    ("Settle", step_settle),
    ("Screenshot", step_screenshot),
    ("Stop device", step_stop_device),
]