"""
Telegram bot: single device, testing setup.

Sends "StartUp" -> runs the step pipeline (see pipeline.py) against one
Android emulator, reporting progress after every step.

Requirements:
    pip install python-telegram-bot --break-system-packages
"""

import logging
import os

from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters

from pipeline import PipelineContext, PIPELINE

# ---------------------------------------------------------------------------
# CONFIG - all overridable via environment variables (see .env.example)
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

AVD_NAME = os.environ.get("AVD_NAME", "TestDevice")
EMULATOR_SERIAL = os.environ.get("EMULATOR_SERIAL", "emulator-5554")

APK_PATH = os.environ.get("APK_PATH", "/data/app.apk")
APP_PACKAGE = os.environ.get("APP_PACKAGE", "")
APP_ACTIVITY = os.environ.get("APP_ACTIVITY", "")

BOOT_TIMEOUT_SECONDS = int(os.environ.get("BOOT_TIMEOUT_SECONDS", "600"))

TRIGGER_START = "StartUp"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Simple in-memory "is a run already in progress" guard - fine for one user.
run_in_progress = False


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

        for step_name, step_fn in PIPELINE:
            result = await step_fn(ctx)
            icon = "✅" if result.success else "❌"
            await context.bot.send_message(chat_id, f"{icon} {step_name}: {result.message}")

            if result.attachment and os.path.exists(result.attachment):
                try:
                    with open(result.attachment, "rb") as f:
                        await context.bot.send_photo(chat_id, photo=f)
                finally:
                    os.remove(result.attachment)

            if not result.continue_pipeline:
                await context.bot.send_message(chat_id, "Pipeline stopped due to failure above.")
                return

        await context.bot.send_message(chat_id, "🎉 All steps complete.")
    finally:
        run_in_progress = False


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()

    if text == TRIGGER_START:
        await handle_start(update, context)
    else:
        await update.message.reply_text(f'Send "{TRIGGER_START}" to begin.')


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN environment variable before running.")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot running (single-device test mode). Waiting for messages...")
    app.run_polling()


if __name__ == "__main__":
    main()
