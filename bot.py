"""
Telegram bot: single device, testing setup.

Commands:
    /start        - what this bot does
    /startdvc     - runs the step pipeline (see pipeline.py) against one
                    Android emulator, reporting progress after every step
    /dvcstatus    - bot/device health check, works even mid-pipeline

Requirements:
    pip install python-telegram-bot --break-system-packages
"""

import asyncio
import logging
import os
import shutil
import subprocess
import time

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from pipeline import PipelineContext, PIPELINE, step_stop_device

# ---------------------------------------------------------------------------
# CONFIG - all overridable via environment variables (see .env.example)
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

AVD_NAME = os.environ.get("AVD_NAME", "TestDevice")
EMULATOR_SERIAL = os.environ.get("EMULATOR_SERIAL", "emulator-5554")

APK_PATH = os.environ.get("APK_PATH", "/data/app.apk")
APP_PACKAGE = os.environ.get("APP_PACKAGE", "")
APP_ACTIVITY = os.environ.get("APP_ACTIVITY", "")

BOOT_TIMEOUT_SECONDS = int(os.environ.get("BOOT_TIMEOUT_SECONDS", "1800"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs every single Telegram API call (including the getUpdates poll
# that fires every ~10s), which drowns out everything useful. Quiet it down
# but keep our own logger, and telegram.ext's higher-level logs, at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Simple in-memory "is a run already in progress" guard - fine for one user.
run_in_progress = False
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


def _get_resource_summary() -> str:
    lines = []

    # Disk usage of the root filesystem
    try:
        total, used, free = shutil.disk_usage("/")
        lines.append(
            f"Disk: {used // (1024**3)}GB used / {total // (1024**3)}GB total "
            f"({free // (1024**3)}GB free)"
        )
    except Exception as e:
        lines.append(f"Disk: unavailable ({e})")

    # Memory usage from /proc/meminfo (no extra dependency needed)
    try:
        meminfo = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, value = line.split(":")
                meminfo[key.strip()] = int(value.strip().split()[0])  # kB
        total_mb = meminfo.get("MemTotal", 0) // 1024
        available_mb = meminfo.get("MemAvailable", 0) // 1024
        used_mb = total_mb - available_mb
        lines.append(f"RAM: {used_mb}MB used / {total_mb}MB total ({available_mb}MB available)")
    except Exception as e:
        lines.append(f"RAM: unavailable ({e})")

    return "\n".join(lines)


async def _get_device_status() -> str:
    try:
        result = await asyncio.to_thread(
            subprocess.run, ["adb", "devices"], capture_output=True, text=True, timeout=10
        )
        device_lines = [
            line for line in result.stdout.strip().splitlines()[1:] if line.strip()
        ]
        if not device_lines:
            # No device attached yet - if an emulator is currently starting,
            # show the tail of its log so boot problems are visible live,
            # not just after a full pipeline timeout.
            from pipeline import _tail_emulator_log
            log_tail = await asyncio.to_thread(_tail_emulator_log)
            return f"No emulator currently running.\nLast emulator log lines:\n{log_tail}"
        return "Device state:\n" + "\n".join(device_lines)
    except Exception as e:
        return f"Device state: unavailable ({e})"


async def handle_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "This bot provisions an Android test device on demand.\n\n"
        "/startdvc - boot the emulator, install the app, screenshot, then shut it down\n"
        "/dvcstatus - check bot/device health, works even while a run is in progress\n"
        "/stopdvc - force-kill the emulator right now, e.g. if it's stuck\n"
        "/resetavd - wipe the AVD entirely if boot keeps timing out (needs a redeploy after)"
    )


async def handle_stopdvc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = PipelineContext(
        serial=EMULATOR_SERIAL,
        avd_name=AVD_NAME,
        apk_path=APK_PATH,
        app_package=APP_PACKAGE,
        app_activity=APP_ACTIVITY,
        boot_timeout=BOOT_TIMEOUT_SECONDS,
    )
    await update.message.reply_text("Stopping device...")
    result = await step_stop_device(ctx)
    logger.info("[Manual stop] %s", result.message)
    await update.message.reply_text(f"✅ {result.message}")


async def handle_resetavd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Wipes the AVD's data directory entirely. Use this if boot keeps timing
    out even after several clean attempts - repeated hard kills (pkill -9)
    from crash recovery can corrupt the userdata image over time, causing
    it to hang on every boot rather than just being slow. entrypoint.sh
    recreates the AVD fresh from scratch the next time the container starts.
    """
    ctx = PipelineContext(
        serial=EMULATOR_SERIAL,
        avd_name=AVD_NAME,
        apk_path=APK_PATH,
        app_package=APP_PACKAGE,
        app_activity=APP_ACTIVITY,
        boot_timeout=BOOT_TIMEOUT_SECONDS,
    )
    await update.message.reply_text("Stopping device and wiping AVD data...")
    await step_stop_device(ctx)

    avd_dir = os.path.expanduser(f"~/.android/avd/{AVD_NAME}.avd")
    avd_ini = os.path.expanduser(f"~/.android/avd/{AVD_NAME}.ini")
    try:
        if os.path.isdir(avd_dir):
            shutil.rmtree(avd_dir)
        if os.path.exists(avd_ini):
            os.remove(avd_ini)
        logger.info("[Reset AVD] Wiped AVD data for '%s'.", AVD_NAME)
        await update.message.reply_text(
            "✅ AVD data wiped. Redeploy/restart the service in Coolify so "
            "entrypoint.sh recreates it fresh, then try /startdvc again."
        )
    except Exception as e:
        logger.error("[Reset AVD] Failed to wipe AVD data: %s", e)
        await update.message.reply_text(f"❌ Failed to wipe AVD data: {e}")


async def handle_dvcstatus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uptime = _format_uptime(time.time() - bot_start_time)
    run_state = "🔄 A run is in progress" if run_in_progress else "🟢 Idle, ready for /startdvc"
    device_status = await _get_device_status()

    message = (
        f"Bot uptime: {uptime}\n"
        f"{run_state}\n\n"
        f"{device_status}\n\n"
        f"{_get_resource_summary()}"
    )
    await update.message.reply_text(message)


async def handle_startdvc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global run_in_progress
    chat_id = update.effective_chat.id

    if run_in_progress:
        await update.message.reply_text("A device is already being set up. Please wait for it to finish.")
        return

    run_in_progress = True
    try:
        ctx = PipelineContext(
            serial=EMULATOR_SERIAL,
            avd_name=AVD_NAME,
            apk_path=APK_PATH,
            app_package=APP_PACKAGE,
            app_activity=APP_ACTIVITY,
            boot_timeout=BOOT_TIMEOUT_SECONDS,
        )

        await update.message.reply_text(f"Starting pipeline ({len(PIPELINE)} steps)...")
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
                    os.remove(result.attachment)

            if not result.continue_pipeline:
                logger.error("Pipeline stopped early due to failure at step: %s", step_name)
                await context.bot.send_message(chat_id, "Pipeline stopped due to failure above.")

                # Don't leave a stuck/failed emulator running - a previous
                # bug did exactly this, leaking a never-booted process for
                # days until the next /startdvc found it and got stuck on
                # the same broken instance. Always try to clean up.
                if step_name != "Stop device":
                    logger.info("Cleaning up device after pipeline failure...")
                    stop_result = await step_stop_device(ctx)
                    log_level = logging.INFO if stop_result.success else logging.ERROR
                    logger.log(log_level, "[Cleanup] %s", stop_result.message)
                    await context.bot.send_message(chat_id, f"🧹 Cleanup: {stop_result.message}")
                return

        logger.info("Pipeline completed successfully.")
        await context.bot.send_message(chat_id, "🎉 All steps complete.")
    finally:
        run_in_progress = False


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN environment variable before running.")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", handle_start_command))
    app.add_handler(CommandHandler("startdvc", handle_startdvc))
    app.add_handler(CommandHandler("dvcstatus", handle_dvcstatus))
    app.add_handler(CommandHandler("stopdvc", handle_stopdvc))
    app.add_handler(CommandHandler("resetavd", handle_resetavd))

    logger.info("Bot running (single-device test mode). Waiting for commands...")
    app.run_polling()


if __name__ == "__main__":
    main()
