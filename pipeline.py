"""
The pipeline that runs when a user sends "StartUp".

Each step is a small async function with the signature:

    async def step(ctx: PipelineContext) -> StepResult

To add new behavior later (e.g. "configure the app", "run a UI script",
"take a screenshot", "grant permissions"), just write a new step function
and append it to PIPELINE at the bottom of this file. Nothing else needs
to change - the bot loop in bot.py just walks the list and reports each
step's result back to the user.
"""

import asyncio
import logging
import os
import subprocess
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class StepResult:
    success: bool
    message: str
    # If False, the pipeline stops here and later steps are skipped.
    continue_pipeline: bool = True
    # Path to a local file (e.g. a screenshot) that bot.py should send to the user.
    attachment: str | None = None


@dataclass
class PipelineContext:
    """Shared state passed to every step. Add fields here as new steps need them."""
    serial: str            # adb serial, e.g. "emulator-5554"
    avd_name: str
    apk_path: str
    app_package: str
    app_activity: str
    boot_timeout: int = 600  # generous default - no KVM means slow boot
    screenshot_dir: str = "/tmp"


# ---------------------------------------------------------------------------
# Individual steps
# ---------------------------------------------------------------------------

EMULATOR_LOG_PATH = "/tmp/emulator.log"


def _cleanup_stale_emulator_state(avd_name: str) -> None:
    """
    A crashed emulator can leave lock files behind in the AVD's data
    directory, which makes the *next* launch fail with:
      "Running multiple emulators with the same AVD is an experimental
       feature. Please use -read-only flag to enable this feature."
    even though nothing is actually running. Since the AVD directory lives
    in a persistent volume, this can survive container restarts too.
    Clear it out before every launch so a past crash never blocks a future run.
    """
    subprocess.run(["pkill", "-9", "-f", f"emulator.*-avd {avd_name}"], capture_output=True)
    subprocess.run(["adb", "kill-server"], capture_output=True)

    avd_dir = os.path.expanduser(f"~/.android/avd/{avd_name}.avd")
    if os.path.isdir(avd_dir):
        for fname in os.listdir(avd_dir):
            if "lock" in fname.lower():
                try:
                    os.remove(os.path.join(avd_dir, fname))
                    logger.info("Removed stale lock file: %s", fname)
                except OSError as e:
                    logger.warning("Could not remove lock file %s: %s", fname, e)


async def step_start_emulator(ctx: PipelineContext) -> StepResult:
    result = await asyncio.to_thread(
        subprocess.run, ["adb", "devices"], capture_output=True, text=True
    )
    if ctx.serial in result.stdout:
        # A device showing up in `adb devices` doesn't mean it finished
        # booting - it could be a stale instance from a previous run that
        # never reached boot_completed (e.g. left running after a timeout).
        # Reusing that blindly just re-waits on the same stuck process.
        # Only reuse it if it actually finished booting; otherwise treat it
        # as stale and restart clean.
        boot_check = await asyncio.to_thread(
            subprocess.run,
            ["adb", "-s", ctx.serial, "shell", "getprop", "sys.boot_completed"],
            capture_output=True, text=True, timeout=15,
        )
        if boot_check.stdout.strip() == "1":
            return StepResult(True, "Emulator already running and booted.")
        logger.warning(
            "Device %s is present but not booted (stale from a previous run) - restarting clean.",
            ctx.serial,
        )

    await asyncio.to_thread(_cleanup_stale_emulator_state, ctx.avd_name)

    logger.info("Starting emulator AVD '%s'...", ctx.avd_name)
    log_file = open(EMULATOR_LOG_PATH, "w")
    subprocess.Popen(
        [
            "emulator",
            "-avd", ctx.avd_name,
            "-no-window",
            "-no-audio",
            "-no-boot-anim",
            "-gpu", "swiftshader_indirect",
            "-accel", "off",   # no KVM available - force software acceleration
            "-no-snapshot",
            # We don't need SMS/GSM telephony emulation for installing and
            # testing an app, and its virtual modem crashes on some Docker
            # network configs (fails to resolve ::1 for its internal
            # socket). Disabling it sidesteps that entirely.
            "-feature", "-ModemSimulator",
            # Without these, the log only shows QEMU's own wrapper messages,
            # not what's actually happening inside the guest OS - meaning a
            # genuine hang and a slow-but-progressing boot look identical
            # from the outside. These make guest kernel/init progress visible.
            "-verbose",
            "-show-kernel",
        ],
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    return StepResult(True, "Emulator starting (this will take several minutes without hardware acceleration)...")


def _tail_emulator_log(lines: int = 15) -> str:
    try:
        with open(EMULATOR_LOG_PATH) as f:
            content = f.readlines()
        tail = "".join(content[-lines:]).strip()
        return tail if tail else "(emulator log is empty)"
    except FileNotFoundError:
        return "(no emulator log found)"
    except Exception as e:
        return f"(could not read emulator log: {e})"


async def step_wait_for_boot(ctx: PipelineContext) -> StepResult:
    elapsed, interval, last_heartbeat = 0, 5, 0
    device_appeared = False

    while elapsed < ctx.boot_timeout:
        if not device_appeared:
            result = await asyncio.to_thread(
                subprocess.run, ["adb", "devices"], capture_output=True, text=True,
            )
            if ctx.serial in result.stdout:
                device_appeared = True
                logger.info("Device %s appeared in adb after %ss.", ctx.serial, elapsed)
        else:
            result = await asyncio.to_thread(
                subprocess.run,
                ["adb", "-s", ctx.serial, "shell", "getprop", "sys.boot_completed"],
                capture_output=True, text=True,
            )
            if result.stdout.strip() == "1":
                return StepResult(True, f"Device finished booting after {elapsed}s.")

        # Heartbeat every ~60s so a slow boot is visibly distinct from a
        # stuck one in the logs, instead of total silence until timeout.
        # Load average is included so a slow-but-alive boot can be
        # correlated with host CPU contention from other services.
        if elapsed - last_heartbeat >= 60:
            load1, load5, load15 = os.getloadavg()
            logger.info(
                "Still waiting for boot (%ss elapsed / %ss timeout, device %s). Host load avg: %.2f, %.2f, %.2f",
                elapsed, ctx.boot_timeout,
                "appeared, waiting for boot_completed" if device_appeared else "not seen by adb yet",
                load1, load5, load15,
            )
            last_heartbeat = elapsed

        await asyncio.sleep(interval)
        elapsed += interval

    log_tail = _tail_emulator_log()
    stage = "device to appear in adb" if not device_appeared else "boot to complete"
    logger.error("Timed out waiting for %s after %ss. Emulator log tail:\n%s", stage, ctx.boot_timeout, log_tail)
    return StepResult(
        False,
        f"Timed out waiting for {stage} after {ctx.boot_timeout}s. Emulator log tail:\n{log_tail}",
        continue_pipeline=False,
    )


async def step_install_apk(ctx: PipelineContext) -> StepResult:
    if not os.path.exists(ctx.apk_path):
        return StepResult(False, f"APK not found at {ctx.apk_path}", continue_pipeline=False)

    result = await asyncio.to_thread(
        subprocess.run,
        ["adb", "-s", ctx.serial, "install", "-r", ctx.apk_path],
        capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    if "Success" in output:
        return StepResult(True, "APK installed successfully.")
    return StepResult(False, f"Install failed: {output.strip()}", continue_pipeline=False)


async def step_launch_app(ctx: PipelineContext) -> StepResult:
    if not ctx.app_package or not ctx.app_activity:
        return StepResult(True, "No package/activity configured, skipping launch.")

    component = f"{ctx.app_package}/{ctx.app_activity}"
    result = await asyncio.to_thread(
        subprocess.run,
        ["adb", "-s", ctx.serial, "shell", "am", "start", "-n", component],
        capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    if "Error" in output:
        return StepResult(False, f"Launch failed: {output.strip()}")
    return StepResult(True, "App launched.")


async def step_settle(ctx: PipelineContext) -> StepResult:
    """Give the app a moment to finish rendering before we screenshot it."""
    await asyncio.sleep(15)
    return StepResult(True, "App should be settled now.")


async def step_screenshot(ctx: PipelineContext) -> StepResult:
    remote_path = "/sdcard/startup_screenshot.png"
    local_path = os.path.join(ctx.screenshot_dir, f"screenshot_{ctx.serial}.png")

    capture = await asyncio.to_thread(
        subprocess.run,
        ["adb", "-s", ctx.serial, "shell", "screencap", "-p", remote_path],
        capture_output=True, text=True,
    )
    if capture.returncode != 0:
        return StepResult(False, f"Screenshot capture failed: {capture.stderr.strip()}")

    pull = await asyncio.to_thread(
        subprocess.run,
        ["adb", "-s", ctx.serial, "pull", remote_path, local_path],
        capture_output=True, text=True,
    )
    if pull.returncode != 0 or not os.path.exists(local_path):
        return StepResult(False, f"Screenshot pull failed: {pull.stderr.strip()}")

    return StepResult(True, "Screenshot captured.", attachment=local_path)


async def step_stop_device(ctx: PipelineContext) -> StepResult:
    result = await asyncio.to_thread(
        subprocess.run,
        ["adb", "-s", ctx.serial, "emu", "kill"],
        capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    # `emu kill` doesn't reliably return a clean exit code across versions,
    # so just report that we sent the command.
    return StepResult(True, "Stop command sent to device.")


# ---------------------------------------------------------------------------
# The pipeline itself - add new steps here as the process grows
# ---------------------------------------------------------------------------

PIPELINE = [
    ("Start device", step_start_emulator),
    ("Wait for boot", step_wait_for_boot),
    ("Install app", step_install_apk),
    ("Launch app", step_launch_app),
    ("Settle", step_settle),
    ("Screenshot", step_screenshot),
    ("Stop device", step_stop_device),
    # Future steps go here, e.g.:
    # ("Grant permissions", step_grant_permissions),
    # ("Configure app", step_configure_app),
    # ("Run onboarding script", step_run_onboarding),
]
