"""
إعدادات البوت.
كل القيم السرية تُقرأ من متغيرات البيئة (Variables في Railway) ولا تُكتب في الكود.
"""
import os
from pathlib import Path


def _load_env_file():
    """عند التشغيل على الحاسوب: يقرأ القيم من ملف .env بجانب bot.py.
    على Railway لا حاجة لهذا الملف لأن القيم تأتي من تبويب Variables."""
    # نقبل الأسماء التي قد ينتج عنها التنزيل أو الحفظ في ويندوز
    folder = Path(__file__).parent
    candidates = [".env", "env", ".env.txt", "env.txt", "_env", "env.env"]
    env_path = next((folder / n for n in candidates if (folder / n).is_file()), None)
    if env_path is None:
        return
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()

_REQUIRED = ["BOT_TOKEN", "ALI_APP_KEY", "ALI_APP_SECRET", "ALI_TRACKING_ID", "OWNER_ID"]
_missing = [k for k in _REQUIRED if not os.environ.get(k)]
if _missing:
    raise SystemExit(
        "❌ قيم ناقصة: " + ", ".join(_missing) + "\n"
        "على الحاسوب: ضعها في ملف اسمه .env بجانب bot.py\n"
        "على Railway: أضفها في تبويب Variables"
    )

# ===== المفاتيح السرية (من متغيرات البيئة) =====
BOT_TOKEN = os.environ["BOT_TOKEN"]              # توكن البوت من BotFather
APP_KEY = os.environ["ALI_APP_KEY"]              # App Key من AliExpress Open Platform
APP_SECRET = os.environ["ALI_APP_SECRET"]        # App Secret
TRACKING_ID = os.environ["ALI_TRACKING_ID"]      # Tracking ID من حساب Portals
OWNER_ID = int(os.environ["OWNER_ID"])           # معرّفك الرقمي في تلغرام

# ===== إعدادات عامة =====
LANGUAGE = os.environ.get("ALI_LANGUAGE", "EN")  # لغة عنوان المنتج: EN أو FR أو ES ...

# الدول المدعومة: الرمز -> الاسم والعلم والعملة التي تُعرض بها الأسعار
# الدول الأوروبية باليورو، والبقية بالدولار.
COUNTRIES = {
    "DZ": {"name": "الجزائر", "flag": "🇩🇿", "currency": "USD"},
    "FR": {"name": "فرنسا", "flag": "🇫🇷", "currency": "EUR"},
    "ES": {"name": "إسبانيا", "flag": "🇪🇸", "currency": "EUR"},
    "CA": {"name": "كندا", "flag": "🇨🇦", "currency": "USD"},
    "AU": {"name": "أستراليا", "flag": "🇦🇺", "currency": "USD"},
}

# ===== قوالب أنواع الروابط =====
# {id} يُستبدل برقم المنتج، ثم يُحوَّل كل رابط إلى رابط إحالة عبر الواجهة الرسمية.
# النص الأول هو عنوان الرابط في البطاقة.
LINK_TEMPLATES = {
    "coins": (
        "🪙 رابط العملات",
        "https://m.aliexpress.com/p/coin-index/index.html?_immersiveMode=true&from=syicon&productIds={id}",
    ),
    "bundle": (
        "📦 رابط الحزمة",
        "https://star.aliexpress.com/share/share.htm?redirectUrl=https://www.aliexpress.com/ssr/300000512/BundleDeals2?productIds={id}",
    ),
}

# ===== الدولة المعتادة لكل نوع عرض =====
# يستعملها قارئ المنشورات حين لا يذكر المنشور نوع العرض (عملات أو حزمة) أو يذكر النوعين:
# فيختار الرابط حسب الدولة المذكورة. غيّرها متى تغيّرت الدولة التي يظهر فيها العرض.
LINK_HINTS = {
    "coins": "AU",   # عروض العملات تظهر عند ضبط دولة الحساب على أستراليا
    "bundle": "DZ",  # عروض الحزمة تظهر عند ضبطها على الجزائر
}

# ===== التحويل إلى الدينار =====
# يُحسب السعر بالدينار بضرب السعر في هذه القيم (لا يُجلب من علي إكسبرس). عدّلها متى تغيّر السعر.
DZD_RATES = {
    "USD": 265,
    "EUR": 280,
}

# مدة الاحتفاظ بالروابط وتفاصيل المنتج وتقييمه في الذاكرة (بالثواني).
# إن أُرسل المنتج نفسه خلالها جاء الرد فوراً، لكن السعر المعروض يكون سعر أول مرة.
CACHE_SECONDS = 48 * 60 * 60
