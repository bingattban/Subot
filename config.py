import os
from dotenv import load_dotenv

# تحميل ملف .env لو كان موجوداً محلياً
# أثناء التطوير على الجهاز أو الهاتف.
load_dotenv()


def _get_positive_int(name: str, default: int) -> int:
    """
    قراءة قيمة رقمية موجبة من متغيرات البيئة.
    عند وجود قيمة غير صالحة يتم استخدام القيمة الافتراضية.
    """
    value = os.getenv(name)

    if value is None or not value.strip():
        return default

    try:
        parsed = int(value)
        if parsed > 0:
            return parsed
    except (TypeError, ValueError):
        pass

    return default


# الإعدادات الأساسية
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small").strip() or "small"
TEMP_DIRECTORY = os.getenv("TEMP_DIRECTORY", "temp").strip() or "temp"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

# مدة الاحتفاظ بالكاش:
# 3 ساعات = 10800 ثانية.
# يمكن تغييرها لاحقاً من .env عبر CACHE_TTL_SECONDS.
CACHE_TTL_SECONDS = _get_positive_int(
    "CACHE_TTL_SECONDS",
    3 * 60 * 60,
)


# التحقق من وجود التوكن سواء في .env
# أو في Variables / Secrets الخاصة بمنصة الاستضافة.
if not BOT_TOKEN:
    raise ValueError(
        "⚠️ خطأ: BOT_TOKEN غير موجود! "
        "تأكد من إضافته في ملف .env محلياً، "
        "أو في قسم Variables and Secrets في منصة الاستضافة "
        "باسم BOT_TOKEN."
    )
