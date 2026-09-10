"""
Telegram bot for the one-device Android test service.

Commands:
    /start      - show available commands
    /startdvc   - run the device pipeline
    /dvcstatus  - show bot, emulator, and host health
    /stopdvc    - stop a stuck run
    /resetavd   - delete the AVD so it can be recreated cleanly

The bot intentionally remains single-device. It now supervises the emulator
carefully, reports boot heartbeats, and cleans up after failures.
"""

import asyncio
import logging
import os
import shutil
import time

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from pipeline import (
    PIPELINE,
    PipelineContext,
    _adb_devices,
    _pid_is_alive,
    _read_pid,
    _tail_emulator_log,
    step_stop_device,
)


TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
AVD_NAME = os.environ.get("AVD_NAME", "TestDevice")
EMULATOR_SERIAL = os.environ.get("EMULATOR_SERIAL", "emulator-5554")
APK_PATH = os.environ.get("APK_PATH", "/data/app.apk")
APP_PACKAGE = os.environ.get("APP_PACKAGE", "")
APP_ACTIVITY = os.environ.get("APP_ACTIVITY", "")
BOOT_TIMEOUT_SECONDS = int(os.environ.get("BOOT_TIMEOUT_SECONDS", "1800"))
ADB_TIMEOUT_SECONDS = int(os.environ.get("ADB_TIMEOUT_SECONDS", "120"))
EMULATOR_ACCEL = os.environ.get("EMULATOR_ACCEL", "auto")
EMULATOR_GPU = os.environ.get("EMULATOR_GPU", "swiftshader_indirect")
USE_SNAPSHOT = os.environ.get("USE_SNAPSHOT", "true").lower() in {"1", "true", "yes", "on"}

_allowed_ids_raw = os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").strip()
ALLOWED_TELEGRAM_USER_IDS = {
    int(value.strip())
    for value in _allowed_ids_raw.split(",")
    if value.strip().lstrip("-").isdigit()
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

run_in_progress = False
active_context: PipelineContext | None = None
bot_start_time = time.time()


def _format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _is_authorized(update: Update) -> bool:
    """Allow all users only when no allowlist is configured."""
    if not ALLOWED_TELEGRAM_USER_IDS:
        return True
    user = update.effective_user
    return bool(user and user.id in ALLOWED_TELEGRAM_USER_IDS)


async def _require_authorized(update: Update) -> bool:
    if _is_authorized(update):
        return True
    if update.effective_message:
        await update.effective_message.reply_text("You are not authorized to use this device bot.")
    logger.warning("Rejected Telegram user %s.", update.effective_user.id if update.effective_user else "unknown")
    return False


def _get_resource_summary() -> str:
    lines = []
    try:
        total, used, free = shutil.disk_usage("/")
        lines.append(
            f"Disk: {used // (1024**3)}GB used / {total // (1024**3)}GB total "
            f"({free // (1024**3)}GB free)"
        )
    except Exception as exc:
        lines.append(f"Disk: unavailable ({exc})")

    try:
        meminfo = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, value = line.split(":")
                meminfo[key.strip()] = int(value.strip().split()[0])
        total_mb = meminfo.get("MemTotal", 0) // 1024
        available_mb = meminfo.get("MemAvailable", 0) // 1024
        used_mb = total_mb - available_mb
        lines.append(f"RAM: {used_mb}MB used / {total_mb}MB total ({available_mb}MB available)")
    except Exception as exc:
        lines.append(f"RAM: unavailable ({exc})")
    return "\n".join(lines)


async def _get_device_status() -> str:
    try:
        devices = await asyncio.to_thread(_adb_devices)
        if devices:
            device_lines = "\n".join(f"{serial}\t{state}" for serial, state in devices.items())
            return f"Device state:\n{device_lines}"
        log_tail = await asyncio.to_thread(_tail_emulator_log, 12)
        pid = _read_pid()
        process_state = f"emulator PID {pid} is alive" if _pid_is_alive(pid) else "no live emulator PID"
        return f"No device in adb ({process_state}).\nLast emulator log lines:\n{log_tail}"
    except Exception as exc:
        return f"Device state: unavailable ({exc})"


def _new_context(
    *,
    stop_requested: asyncio.Event | None = None,
    progress=None,
) -> PipelineContext:
    return PipelineContext(
        serial=EMULATOR_SERIAL,
        avd_name=AVD_NAME,
        apk_path=APK_PATH,
        app_package=APP_PACKAGE,
        app_activity=APP_ACTIVITY,
        boot_timeout=BOOT_TIMEOUT_SECONDS,
        adb_timeout=ADB_TIMEOUT_SECONDS,
        emulator_accel=EMULATOR_ACCEL,
        emulator_gpu=EMULATOR_GPU,
        use_snapshot=USE_SNAPSHOT,
        stop_requested=stop_requested,
        progress=progress,
    )


async def handle_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return
    await update.effective_message.reply_text(
        "This bot runs one Android test device on demand.\n\n"
        "/startdvc - boot the emulator, install the app, screenshot, then stop it\n"
        "/dvcstatus - check device, bot, and host health\n"
        "/stopdvc - stop the emulator if a run is stuck\n"
        "/resetavd - delete the AVD and recreate it after a restart\n\n"
        "You can also send StartUp."
    )


async def handle_stopdvc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return

    global active_context
    await update.effective_message.reply_text("Stopping device and cancelling the active run...")
    if active_context:
        active_context.stop_requested = active_context.stop_requested or asyncio.Event()
        active_context.stop_requested.set()
        ctx = active_context
    else:
        ctx = _new_context()

    result = await step_stop_device(ctx)
    logger.info("[Manual stop] %s", result.message)
    await update.effective_message.reply_text(f"✅ {result.message}")


async def handle_resetavd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return
    if run_in_progress:
        await update.effective_message.reply_text(
            "A run is active. Use /stopdvc first, wait for cleanup, then retry /resetavd."
        )
        return

    ctx = _new_context()
    await update.effective_message.reply_text("Stopping device and wiping the AVD...")
    await step_stop_device(ctx)

    avd_dir = os.path.expanduser(f"~/.android/avd/{AVD_NAME}.avd")
    avd_ini = os.path.expanduser(f"~/.android/avd/{AVD_NAME}.ini")
    try:
        if os.path.isdir(avd_dir):
            shutil.rmtree(avd_dir)
        if os.path.exists(avd_ini):
            os.remove(avd_ini)
        logger.info("[Reset AVD] Wiped AVD data for '%s'.", AVD_NAME)
        await update.effective_message.reply_text(
            "✅ AVD wiped. Restart/redeploy the service so entrypoint.sh recreates it, "
            "then run /startdvc. The next boot will be a fresh cold boot."
        )
    except Exception as exc:
        logger.error("[Reset AVD] Failed to wipe AVD data: %s", exc)
        await update.effective_message.reply_text(f"❌ Failed to wipe AVD data: {exc}")


async def handle_dvcstatus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return
    uptime = _format_uptime(time.time() - bot_start_time)
    run_state = "🔄 A run is in progress" if run_in_progress else "🟢 Idle, ready for /startdvc"
    acceleration = "KVM" if os.path.exists("/dev/kvm") else "software emulation"
    message = (
        f"Bot uptime: {uptime}\n"
        f"{run_state}\n"
        f"Acceleration available: {acceleration}\n\n"
        f"{await _get_device_status()}\n\n"
        f"{_get_resource_summary()}"
    )
    await update.effective_message.reply_text(message)


async def _run_pipeline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global run_in_progress, active_context
    chat_id = update.effective_chat.id

    if run_in_progress:
        await update.effective_message.reply_text(
            "A device is already being tested. Use /dvcstatus to inspect it or /stopdvc to cancel it."
        )
        return

    stop_requested = asyncio.Event()

    async def send_progress(message: str) -> None:
        await context.bot.send_message(chat_id, f"ℹ️ {message}")

    ctx = _new_context(stop_requested=stop_requested, progress=send_progress)
    run_in_progress = True
    active_context = ctx
    cleaned_up = False

    try:
        await update.effective_message.reply_text(
            f"Starting pipeline ({len(PIPELINE)} steps)... "
            f"Boot timeout: {BOOT_TIMEOUT_SECONDS}s."
        )
        logger.info("Pipeline started (%s steps).", len(PIPELINE))

        for step_name, step_fn in PIPELINE:
            result = await step_fn(ctx)
            icon = "✅" if result.success else "❌"
            log_level = logging.INFO if result.success else logging.ERROR
            logger.log(log_level, "[%s] %s", step_name, result.message)
            await context.bot.send_message(chat_id, f"{icon} {step_name}: {result.message}")

            if result.attachment and os.path.exists(result.attachment):
                try:
                    with open(result.attachment, "rb") as f:
                        await context.bot.send_photo(chat_id, photo=f)
                finally:
                    try:
                        os.remove(result.attachment)
                    except FileNotFoundError:
                        pass

            if step_name == "Stop device":
                cleaned_up = True

            if not result.continue_pipeline:
                await context.bot.send_message(chat_id, "Pipeline stopped due to the failure above.")
                break

        else:
            await context.bot.send_message(chat_id, "🎉 All steps complete.")
    except Exception as exc:
        logger.exception("Pipeline crashed.")
        try:
            await context.bot.send_message(chat_id, f"❌ Pipeline error: {exc}")
        except Exception:
            logger.exception("Could not report pipeline error to Telegram.")
    finally:
        if not cleaned_up:
            logger.info("Cleaning up device after pipeline exit...")
            stop_result = await step_stop_device(ctx)
            logger.info("[Cleanup] %s", stop_result.message)
            try:
                await context.bot.send_message(chat_id, f"🧹 Cleanup: {stop_result.message}")
            except Exception:
                logger.exception("Could not report cleanup result to Telegram.")
        active_context = None
        run_in_progress = False


async def handle_startdvc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return
    await _run_pipeline(update, context)


async def handle_startup_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_authorized(update):
        return
    await _run_pipeline(update, context)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN environment variable before running.")
    if not ALLOWED_TELEGRAM_USER_IDS:
        logger.warning(
            "ALLOWED_TELEGRAM_USER_IDS is empty: any Telegram user who finds the bot can run it."
        )

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", handle_start_command))
    app.add_handler(CommandHandler("startdvc", handle_startdvc))
    app.add_handler(CommandHandler("dvcstatus", handle_dvcstatus))
    app.add_handler(CommandHandler("stopdvc", handle_stopdvc))
    app.add_handler(CommandHandler("resetavd", handle_resetavd))
    app.add_handler(
        MessageHandler(filters.TEXT & filters.Regex(r"(?i)^\s*startup\s*$"), handle_startup_text)
    )

    logger.info("Bot running in one-device mode. Waiting for commands...")
    app.run_polling()


if __name__ == "__main__":
    main()