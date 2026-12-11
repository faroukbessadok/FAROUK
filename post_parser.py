"""
قراءة منشورات قنوات العروض: الدولة المذكورة، والسعر، ونوع العرض (عملات أو حزمة).
"""
import re
from dataclasses import dataclass

import config

# أسماء الدول كما تُكتب في القنوات (بعد حذف حرف التطويل ـ)
COUNTRY_WORDS = {
    "AU": ["🇦🇺", "أستراليا", "استراليا", "اوستراليا", "australia", "australie"],
    "DZ": ["🇩🇿", "الجزائر", "algeria", "algérie", "algerie"],
    "FR": ["🇫🇷", "فرنسا", "france"],
    "ES": ["🇪🇸", "إسبانيا", "اسبانيا", "spain", "espagne"],
    "CA": ["🇨🇦", "كندا", "canada"],
}
COINS_WORDS = ["عملات", "العملات", "النقاط", "نقاط", "كوينز", "coins", "coin"]
BUNDLE_WORDS = ["بندل", "البندل", "حزمة", "الحزمة", "bundle"]
COUPON_WORDS = ["كوبون", "كوبـون", "قسيمة", "coupon", "code", "كود"]
PRICE_LINE_WORDS = ["السعر", "سعر", "price", "prix"]

PRICE_RE = re.compile(r"([$€])\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*([$€])")
CURRENCY = {"$": "USD", "€": "EUR"}


@dataclass
class PostInfo:
    country: str | None = None
    price: float | None = None
    currency: str | None = None
    link_key: str | None = None


def _normalize(text: str) -> str:
    text = text.replace("ـ", "")                     # حرف التطويل ـ
    text = re.sub(r"[ً-ْ]", "", text)           # التشكيل
    return text.lower()


def _find_country(text: str):
    best, best_pos = None, None
    for code, words in COUNTRY_WORDS.items():
        for w in words:
            pos = text.find(w)
            if pos != -1 and (best_pos is None or pos < best_pos):
                best, best_pos = code, pos
    return best


def _prices_in_line(line: str):
    for m in PRICE_RE.finditer(line):
        sym = m.group(1) or m.group(4)
        amount = m.group(2) or m.group(3)
        rest = line[m.end():].lstrip()
        if rest.startswith("/"):        # صيغة كوبون مثل $3/15
            continue
        try:
            yield float(amount.replace(",", ".")), CURRENCY[sym]
        except ValueError:
            continue


def _find_price(text: str, link_key: str | None):
    lines = [l for l in text.splitlines() if l.strip()]
    # نتجاهل أسطر الكوبونات، وأسطر سعر النوع الآخر (مثلاً سعر البندل حين يكون الرابط للعملات)
    other = BUNDLE_WORDS if link_key == "coins" else COINS_WORDS if link_key == "bundle" else []
    normal = [l for l in lines
              if not any(w in l for w in COUPON_WORDS) and not any(w in l for w in other)]
    # الأولوية لسطر فيه كلمة «السعر»، ثم أول سعر في سطر ليس كوبوناً
    for group in ([l for l in normal if any(w in l for w in PRICE_LINE_WORDS)], normal):
        for line in group:
            for price in _prices_in_line(line):
                return price
    return None, None


def _find_link_key(text: str, country: str | None):
    has_coins = any(w in text for w in COINS_WORDS)
    has_bundle = any(w in text for w in BUNDLE_WORDS)
    if has_coins and not has_bundle:
        return "coins"
    if has_bundle and not has_coins:
        return "bundle"
    # إن ذُكر النوعان أو لم يُذكر أي منهما: نختار حسب الدولة (من LINK_HINTS)
    for key, code in config.LINK_HINTS.items():
        if code == country and key in config.LINK_TEMPLATES:
            return key
    return next(iter(config.LINK_TEMPLATES))


def parse_post(text: str) -> PostInfo:
    t = _normalize(text or "")
    info = PostInfo()
    info.country = _find_country(t)
    # دولة غير معروفة: رابط العملات لأنه يصلح لكل الدول، ونتجاهل سعر الحزمة إن ذُكر
    info.link_key = _find_link_key(t, info.country) if info.country else "coins"
    info.price, info.currency = _find_price(t, info.link_key)
    return info
