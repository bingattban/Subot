import logging
import os
from threading import Thread

from flask import Flask
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BOT_TOKEN, LOG_LEVEL
from runtime_safety import (configure_logging, owner_id, owner_only, polling_ready,
                            python_runtime, telegram_builder, run_telegram_polling, report_polling_error,
                            runtime_report_command, source_fingerprint, runtime_logs_command)

# إعداد الـ Logging قبل إنشاء الخدمة.
configure_logging(getattr(logging, LOG_LEVEL, logging.INFO))
from handlers import start_command, library_command, resume_command, status_command, help_command, diagnostics_command, handle_message, subtitle_service, video_choice_callback, test_relay_command
from movie_telegram import movie_telegram, CALLBACK_PATTERN
from video_selection import CALLBACK_PATTERN as VIDEO_CALLBACK_PATTERN
logger = logging.getLogger(__name__)


# ---------------------------------------------------------
# خادم ويب بسيط خاص بـ Hugging Face Space.
# يعمل بوت Telegram بنظام Polling في الخلفية.
# ---------------------------------------------------------
app = Flask(__name__)
_polling_application = None


@app.route("/")
def home():
    return "Subot web server", 200


@app.route("/health")
def health():
    return {"status": "alive"}, 200


@app.route("/ready")
def ready():
    active = polling_ready(_polling_application)
    return {"status": "polling" if active else "not_ready"}, 200 if active else 503


def run_web_server():
    """تشغيل Flask على منفذ Hugging Face."""
    port = int(os.environ.get("PORT", 8080))

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
        threaded=True,
    )


def keep_alive():
    """تشغيل خادم الويب في Thread منفصل دون تعطيل Telegram Bot."""
    thread = Thread(
        target=run_web_server,
        name="huggingface-web-server",
        daemon=True,
    )
    thread.start()


async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    """تسجيل أي خطأ غير معالج داخل Telegram Application."""
    error = context.error
    if report_polling_error(update, error, logger):
        return

    if error is not None:
        logger.error(
            "حدث خطأ غير معالج أثناء معالجة تحديث Telegram",
            exc_info=(
                type(error),
                error,
                error.__traceback__,
            ),
        )
    else:
        logger.error(
            "حدث خطأ غير معالج أثناء معالجة تحديث Telegram"
        )


def main(serve_web=True):
    """تشغيل خادم Hugging Face وبوت Telegram."""
    global _polling_application
    logger.info("Public source fingerprint v1: %s", source_fingerprint())
    version, expected = python_runtime()
    if expected:
        logger.info("Python runtime %s matches deployment target 3.11", version)
    else:
        logger.warning("Python runtime %s differs from deployment target 3.11; compatibility mode", version)
    owner = owner_id(os.getenv("BOT_OWNER_ID"))
    if owner is None:
        logger.warning("BOT_OWNER_ID is not configured; bot access is unrestricted")
    if serve_web:
        logger.info("جاري تشغيل خادم الويب على المنفذ %s", os.environ.get("PORT", 8080))
        keep_alive()
    else:
        logger.info("واجهة Gradio تعمل؛ تشغيل Telegram دون خادم Flask إضافي")

    # تبقى الطلبات الأخرى في الانتظار بينما تعمل مهمة واحدة.
    application = telegram_builder(Application.builder().token(BOT_TOKEN)).build()

    application.add_handler(
        CommandHandler(
            "start",
            owner_only(start_command, owner),
        )
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            owner_only(handle_message, owner),
            block=False,
        )
    )

    application.add_handler(CallbackQueryHandler(owner_only(movie_telegram.choose, owner), pattern=CALLBACK_PATTERN, block=False))
    application.add_handler(CallbackQueryHandler(owner_only(video_choice_callback, owner), pattern=VIDEO_CALLBACK_PATTERN, block=False))

    application.add_handler(CommandHandler("library", owner_only(library_command, owner)))
    application.add_handler(CommandHandler("resume", owner_only(resume_command, owner), block=False))

    application.add_handler(CommandHandler("status", owner_only(status_command, owner)))
    application.add_handler(CommandHandler("help", owner_only(help_command, owner)))

    if owner is not None:
        application.add_handler(CommandHandler("diagnostics", owner_only(diagnostics_command, owner), block=False))
        application.add_handler(CommandHandler("testrelay", owner_only(test_relay_command, owner), block=False))
        application.add_handler(CommandHandler("report", owner_only(runtime_report_command, owner), block=False))
        application.add_handler(CommandHandler("logs", owner_only(runtime_logs_command, owner), block=False))
        application.add_handler(CommandHandler(["testproviders", "testprovides"], owner_only(movie_telegram.test_providers, owner), block=False))

    application.add_error_handler(
        error_handler
    )

    logger.info(
        "جاري بدء Telegram polling."
    )

    subtitle_service.corpus_setup.start()
    subtitle_service.opus_setup.start()
    subtitle_service.nllb_setup.start()
    _polling_application = application
    try:
        run_telegram_polling(application, Update.ALL_TYPES)
    finally:
        _polling_application = None
        subtitle_service.corpus_setup.stop()
        subtitle_service.opus_setup.stop()
        subtitle_service.nllb_setup.stop()
        subtitle_service.translation_memory.maintain()
        subtitle_service.translation_memory.close()
        subtitle_service.subtitle_corpus.close()


if __name__ == "__main__":
    main()
