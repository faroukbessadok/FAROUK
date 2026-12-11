"""
بوت تلغرام شخصي لتوليد روابط الإحالة في علي إكسبرس.
"""
import asyncio
import html
import logging
import time
from datetime import date, datetime, timedelta, timezone

import httpx
from telegram import Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from aliexpress_api import AliExpressClient, AliExpressError
from link_parser import USER_AGENT, extract_product_id
from post_parser import PostInfo, parse_post

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

ali = AliExpressClient(config.APP_KEY, config.APP_SECRET, config.TRACKING_ID)
http = httpx.AsyncClient(timeout=15, headers={"User-Agent": USER_AGENT})

CAPTION_LIMIT = 1024
BUNDLE_COUNTRY = "DZ"  # رابط الحزمة في الوضع (أ) خاص بالجزائر
FEEDBACK_URL = "https://feedback.aliexpress.com/pc/searchEvaluation.do"


# ================= الذاكرة المؤقتة =================
class TTLCache:
    """ذاكرة مؤقتة: كل قيمة تبقى CACHE_SECONDS ثم تُهمل. تُحذف أقدم القيم إن امتلأت."""

    def __init__(self, max_items: int = 3000):
        self._data: dict = {}
        self._max = max_items

    def get(self, key):
        item = self._data.get(key)
        if item is None:
            return None
        if time.time() - item[0] >= config.CACHE_SECONDS:
            del self._data[key]
            return None
        return item

    def set(self, key, value):
        self._data.pop(key, None)
        while len(self._data) >= self._max:
            self._data.pop(next(iter(self._data)))
        self._data[key] = (time.time(), value)


_links_cache = TTLCache()
_product_cache = TTLCache()
_rating_cache = TTLCache()


# ================= تنبيه الأعطال =================
ALERT_INTERVAL = 30 * 60  # رسالة واحدة كحد أقصى لكل نوع خطأ كل 30 دقيقة
_last_alert: dict[str, float] = {}
_tg_bot = None  # يُضبط في main()


async def alert(kind: str, title: str, detail: str):
    """يرسل لصاحب البوت رسالة عن عطل، دون تكرار النوع نفسه خلال 30 دقيقة."""
    now = time.time()
    if _tg_bot is None or now - _last_alert.get(kind, 0) < ALERT_INTERVAL:
        return
    _last_alert[kind] = now
    try:
        await _tg_bot.send_message(
            config.OWNER_ID,
            f"🚨 <b>تنبيه: {html.escape(title)}</b>\n<code>{html.escape(detail[:500])}</code>\n\n"
            "<i>لن أنبّهك عن هذا النوع من الأعطال مرة أخرى قبل 30 دقيقة.</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:  # إن تعذّر الإرسال نفسه (انقطاع الإنترنت مثلاً) نكتفي بالسجل
        log.warning("تعذر إرسال التنبيه: %s", e)


def _ali_error_kind(e: Exception) -> str:
    """نوع الخطأ لحساب مهلة الـ30 دقيقة: رمز خطأ علي إكسبرس أو نوع خطأ الشبكة."""
    if isinstance(e, AliExpressError):
        return "ali:" + str(e).split(":", 1)[0]
    return "ali:" + type(e).__name__


async def alert_ali(e: Exception):
    await alert(_ali_error_kind(e), "فشل الاتصال بعلي إكسبرس", str(e) or type(e).__name__)


# ================= جلب البيانات =================
async def get_links(pid: str) -> dict:
    cached = _links_cache.get(pid)
    if cached:
        return cached[1]
    sources = {key: tpl.format(id=pid) for key, (_, tpl) in config.LINK_TEMPLATES.items()}
    generated = await ali.generate_links(list(sources.values()))
    links = {key: generated.get(src) for key, src in sources.items()}
    if all(links.values()):  # لا نحفظ نتيجة ناقصة، لنحاول من جديد في المرة القادمة
        _links_cache.set(pid, links)
    return links


_fetch_errors: dict[tuple, str] = {}  # سبب آخر فشل لكل (منتج، دولة)


async def fetch_product(pid: str, country: str):
    """يجلب تفاصيل المنتج لدولة معيّنة. إن فشل، يحاول دون تحديد الدولة،
    ويحفظ سبب الفشل ليظهر في البطاقة."""
    currency = config.COUNTRIES[country]["currency"]
    key = (pid, country, currency)
    cached = _product_cache.get(key)
    if cached:
        return cached[1]

    product, reason, error = None, None, None
    for ship_to in (country, None):
        try:
            product = await ali.product_details(pid, ship_to, currency, config.LANGUAGE)
        except (AliExpressError, httpx.HTTPError) as e:
            reason, error = str(e) or type(e).__name__, e
            log.warning("تعذر جلب تفاصيل المنتج %s (%s): %s", pid, ship_to or "دون دولة", e)
            continue
        if product:
            if ship_to is None:
                product = dict(product, _generic_price=True)
            break
        reason = "الواجهة أعادت نتيجة فارغة (المنتج غير متاح للإحالة أو للدولة)"
        log.warning("نتيجة فارغة للمنتج %s (%s)", pid, ship_to or "دون دولة")

    if product:
        _fetch_errors.pop(key, None)
        _product_cache.set(key, product)
    else:
        _fetch_errors[key] = reason or "سبب غير معروف"
        if error:  # فشل اتصال، لا مجرد منتج غير متاح
            await alert_ali(error)
    return product


async def fetch_rating(pid: str) -> float | None:
    """متوسط تقييم المنتج من 5، من صفحة التقييمات العامة في علي إكسبرس.
    يعيد None إن لم يكن للمنتج تقييمات أو تعذّر الجلب."""
    cached = _rating_cache.get(pid)
    if cached:
        return cached[1]
    try:
        r = await http.get(FEEDBACK_URL, params={
            "productId": pid, "lang": "en_US", "page": 1, "pageSize": 1,
            "filter": "all", "sort": "complex_default",
        }, headers={"Referer": "https://www.aliexpress.com/"})
        r.raise_for_status()
        stat = (r.json().get("data") or {}).get("productEvaluationStatistic") or {}
    except (httpx.HTTPError, ValueError) as e:
        log.warning("تعذر جلب تقييم المنتج %s: %s", pid, e)
        await alert("feedback", "تعذّر جلب تقييم المنتج من صفحة التقييمات",
                    f"{type(e).__name__}: {e}")
        return None  # لا نحفظ الفشل، لنحاول من جديد في المرة القادمة
    star = _num(stat.get("evarageStar"))
    rating = star if star and _num(stat.get("totalNum")) else None
    _rating_cache.set(pid, rating)
    return rating


# ================= تنسيق البطاقة =================
def _num(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


LRM = "‎"  # علامة اتجاه تمنع انقلاب الأرقام والرموز داخل النص العربي
RLM = "‏"
# علامة «≈» بين رقمين تُلصقهما في كتلة واحدة من اليسار إلى اليمين، فينفصل «دج» عن رقمه.
# إحاطتها بعلامتي RLM تُبقي كل رقم في مكانه داخل السطر العربي.
APPROX = f" {RLM}≈{RLM} "
SYMBOLS = {"USD": "$", "EUR": "€"}


def _ltr(text) -> str:
    return f"{LRM}{text}{LRM}"


def _fmt_price(value, currency):
    n = _num(value)
    if n is None:
        return "—"
    sym = SYMBOLS.get(currency)
    return _ltr(f"{sym}{n:.2f}" if sym else f"{n:.2f} {currency}")


def _fmt_dzd(value, currency):
    """يحوّل السعر إلى الدينار بالأسعار المحددة في config (لا يُجلب من علي إكسبرس)."""
    n, rate = _num(value), config.DZD_RATES.get(currency)
    if n is None or not rate:
        return None
    return f"{_ltr(f'{round(n * rate):,}')} دج"


def _price_line(label: str, value, currency, note: str = "") -> str | None:
    if _num(value) is None:
        return None
    line = f"💰 {label}: <b>{_fmt_price(value, currency)}</b>"
    dzd = _fmt_dzd(value, currency)
    if dzd:
        line += f"{APPROX}<b>{dzd}</b>"
    return line + note


def _regular_price_line(product, label: str) -> str | None:
    """سطر السعر العادي من الواجهة الرسمية، حين لا يتوفر سعر العملات أو الحزمة."""
    if not product:
        return None
    note = " (السعر العادي)"
    if product.get("_generic_price"):
        note = " (السعر العادي، سعر عام تعذّر جلبه لهذه الدولة)"
    return _price_line(label, product.get("target_sale_price"),
                       product.get("target_sale_price_currency"), note)


def build_card(pid: str, product, links: dict, country: str, rating: float | None = None,
               title_max: int = 110, post: PostInfo | None = None) -> str:
    out = ["🛍️ <b>معلومات عن المنتج</b> 🛍️", ""]

    # --- العنوان ---
    if product:
        title = (product.get("product_title") or "").strip()
        if len(title) > title_max:
            title = title[:title_max].rstrip() + "…"
        out.append(f"💥 {html.escape(title)}")
    else:
        out.append(f"🆔 المنتج: <code>{pid}</code>")
    out.append("")

    # السعر الذي تُحسب عليه العمولة
    commission_price, commission_cur = None, None
    if product:
        commission_price = product.get("target_sale_price")
        commission_cur = product.get("target_sale_price_currency")

    if post:
        # --- الوضع (ب): منشور من قناة، رابط واحد لدولة المنشور ---
        c = config.COUNTRIES[country]
        label = config.LINK_TEMPLATES[post.link_key][0]
        out.append(f"<b>{label} ({c['flag']} {c['name']}):</b>")
        out.append(links.get(post.link_key) or "غير متاح")
        if post.price is not None:
            out.append(_price_line("السعر", post.price, post.currency, " (من المنشور)"))
            commission_price, commission_cur = post.price, post.currency
        else:
            line = _regular_price_line(product, "السعر")
            if line:
                out.append(line)
    else:
        # --- الوضع (أ): رابط وحده، رابط العملات لكل الدول ورابط الحزمة للجزائر ---
        b = config.COUNTRIES[BUNDLE_COUNTRY]
        sections = [
            ("coins", "(لكل الدول)"),
            ("bundle", f"({b['flag']} {b['name']})"),
        ]
        for i, (key, where) in enumerate(sections):
            if i:
                out.append("")
            out.append(f"<b>{config.LINK_TEMPLATES[key][0]} {where}:</b>")
            out.append(links.get(key) or "غير متاح")
            # سعر العملات وسعر الحزمة لا تعطيهما الواجهة الرسمية، فنعرض السعر العادي
            line = _regular_price_line(product, "السعر")
            if line:
                out.append(line)

    # --- معلومات المنتج ---
    info = []
    if product:
        volume = _num(product.get("lastest_volume"))
        if volume:
            info.append(f"🛒 عدد المبيعات: {_ltr(f'{int(volume):,}')}")
        if rating:
            info.append(f"⭐ تقييم المنتج: {_ltr(f'{rating:g}/5')}")
        shop = product.get("shop_name")
        if shop:
            shop_url = product.get("shop_url")
            shop_txt = html.escape(shop)
            if shop_url:
                shop_txt = f'<a href="{html.escape(shop_url)}">{shop_txt}</a>'
            info.append(f"🏪 المتجر: {shop_txt}")
        rate = _num(str(product.get("commission_rate") or "").rstrip("%"))
        if rate:
            line = f"💵 عمولتك: {_ltr(f'{rate:g}%')}"
            if _num(commission_price):
                line += f"{APPROX}{_fmt_price(_num(commission_price) * rate / 100, commission_cur)}"
            info.append(line)
    else:
        reason = _fetch_errors.get((pid, country, config.COUNTRIES[country]["currency"]),
                                   "سبب غير معروف")
        info.append("⚠️ تعذّر جلب معلومات المنتج.")
        info.append(f"السبب: <code>{html.escape(reason[:200])}</code>")

    out.append("")
    out.extend(info)
    return "\n".join(l for l in out if l is not None)


def card_for_photo(pid, product, links, country, rating=None, post=None) -> str | None:
    """نسخة البطاقة التي تتسع لتعليق الصورة (1024 حرفاً)، أو None إن لم تتسع."""
    for title_max in (110, 60, 30):
        text = build_card(pid, product, links, country, rating, title_max, post)
        if len(text) <= CAPTION_LIMIT:
            return text
    return None


# ================= إرسال البطاقة =================
async def send_card(msg: Message, pid: str, product, links: dict, country: str,
                    rating: float | None = None, post: PostInfo | None = None):
    image = product.get("product_main_image_url") if product else None
    if image:
        caption = card_for_photo(pid, product, links, country, rating, post)
        if caption:
            try:
                await msg.reply_photo(image, caption=caption, parse_mode=ParseMode.HTML)
                return
            except BadRequest as e:
                log.warning("تعذر إرسال الصورة: %s", e)
    await msg.reply_text(build_card(pid, product, links, country, rating, post=post),
                         parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ================= المعالجات =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "أهلاً 👋\n"
        "أرسل لي رابط أي منتج من علي إكسبرس، أو حوّل لي منشوراً من قناة عروض، "
        "أو أرسل رقم المنتج وحده.\n\n"
        "سأعطيك رابط العملات ورابط الحزمة مع السعر والعمولة ومعلومات المنتج.\n"
        "وإن أرسلت منشوراً من قناة، أعطيك الرابط المناسب للدولة المذكورة فيه بسعر المنشور.\n\n"
        "الأمر /stats: الطلبات والعمولات لآخر 7 و30 و60 يوماً."
    )


def collect_text(msg: Message) -> str:
    """يجمع النص والتعليق والروابط المخفية خلف الكلمات (شائعة في قنوات العروض)."""
    parts = [msg.text or msg.caption or ""]
    for ent in list(msg.entities or []) + list(msg.caption_entities or []):
        if ent.url:
            parts.append(ent.url)
    return " ".join(parts)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    wait = await msg.reply_text("⏳ جارٍ المعالجة...")

    pid = await extract_product_id(collect_text(msg), http)
    if not pid:
        await wait.edit_text("❌ لم أجد رابط منتج من علي إكسبرس في رسالتك.")
        return

    # منشور من قناة: نقرأ منه الدولة والسعر ونعطي رابطاً واحداً.
    # رابط وحده (أو نص بلا دولة ولم يُحوَّل من قناة): الوضع العادي برابطين.
    post = parse_post(msg.text or msg.caption or "")
    forwarded = getattr(msg, "forward_origin", None) is not None
    if not (post.country or (forwarded and post.price is not None)):
        post = None
    country = (post.country if post and post.country else None) or BUNDLE_COUNTRY

    # تقييم المنتج من موقع آخر، فيُجلب بالتوازي مع طلبات الواجهة الرسمية
    rating_task = asyncio.create_task(fetch_rating(pid))
    try:
        links = await get_links(pid)
    except (AliExpressError, httpx.HTTPError) as e:
        rating_task.cancel()
        log.error("فشل توليد الروابط للمنتج %s: %s", pid, e)
        await alert_ali(e)
        await wait.edit_text(f"❌ فشل توليد روابط الإحالة:\n<code>{html.escape(str(e))}</code>",
                             parse_mode=ParseMode.HTML)
        return
    product = await fetch_product(pid, country)
    rating = await rating_task

    await wait.delete()
    await send_card(msg, pid, product, links, country, rating, post)


# حالات الطلبات في واجهة علي إكسبرس، وكيف نعرضها
ORDER_GROUPS = {
    "pending": ["Payment Completed"],
    "confirmed": ["Buyer Confirmed Receipt", "Completed Settlement"],
    "invalid": ["Invalid"],
}


STATS_PERIODS = [7, 30, 60]
STATS_DELAY_DAYS = 2  # الموقع يعرض البيانات بتأخير يومين، فننتهي حيث ينتهي ليتطابق الرقمان


def _pacific_today() -> date:
    """تاريخ اليوم بتوقيت المحيط الهادئ (PST/PDT)، وهو توقيت أوقات الطلبات وموقع Portals.
    نحسبه يدوياً لأن ويندوز لا يحمل جداول المناطق الزمنية دون حزمة إضافية."""
    utc = datetime.now(timezone.utc)
    year = utc.year
    march = datetime(year, 3, 1, tzinfo=timezone.utc)
    dst_start = march + timedelta(days=(6 - march.weekday()) % 7 + 7, hours=10)  # الأحد الثاني من مارس
    nov = datetime(year, 11, 1, tzinfo=timezone.utc)
    dst_end = nov + timedelta(days=(6 - nov.weekday()) % 7, hours=9)            # الأحد الأول من نوفمبر
    offset = -7 if dst_start <= utc < dst_end else -8
    return (utc + timedelta(hours=offset)).date()


def _cents(value) -> float:
    return (_num(value) or 0) / 100  # الواجهة تعطي المبالغ بالسنت


def _in_days(order, field: str, first: date, last: date) -> bool:
    day = (order.get(field) or "")[:10]
    return first.isoformat() <= day <= last.isoformat()


def _stats_block(days: int, groups: dict, last: date) -> list[str]:
    """أعمدة لوحة Portals نفسها: الطلبات المدفوعة في الفترة، والطلبات المكتملة فيها."""
    first = last - timedelta(days=days - 1)
    paid = [o for o in groups["pending"] + groups["confirmed"]
            if _in_days(o, "paid_time", first, last)]
    done = [o for o in groups["confirmed"] if _in_days(o, "finished_time", first, last)]
    invalid = [o for o in groups["invalid"] if _in_days(o, "paid_time", first, last)]

    title = "آخر 7 أيام" if days == 7 else f"آخر {days} يوماً"
    span = _ltr(f"{first:%m/%d} – {last:%m/%d}")
    paid_sum = sum(_cents(o.get("estimated_paid_commission")) for o in paid)
    done_sum = sum(_cents(o.get("estimated_finished_commission")) for o in done)
    lines = [
        f"📅 <b>{title}</b> ({span}):",
        f"🛒 الطلبات المدفوعة: {_ltr(len(paid))}",
        f"⏳ أرباحها التقديرية: <b>{_fmt_price(paid_sum, 'USD')}</b>",
        f"✅ الطلبات المكتملة: {_ltr(len(done))}",
        f"💵 أرباحها التقديرية: <b>{_fmt_price(done_sum, 'USD')}</b>",
    ]
    if invalid:
        lines.append(f"❌ طلبات ملغاة: {_ltr(len(invalid))}")
    return lines


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    wait = await update.effective_message.reply_text("⏳ جارٍ جلب الإحصائيات...")
    last = _pacific_today() - timedelta(days=STATS_DELAY_DAYS)
    first = last - timedelta(days=max(STATS_PERIODS) - 1)
    end_time = f"{_pacific_today()} 23:59:59"
    # الطلب المكتمل في الفترة قد يكون دُفع قبلها بأشهر، فنوسّع البحث عنه
    # إلى أقصى ما تقبله الواجهة (180 يوماً بين البداية والنهاية)
    starts = {"pending": first, "invalid": first,
              "confirmed": _pacific_today() - timedelta(days=179)}
    groups = {}
    try:
        for key, statuses in ORDER_GROUPS.items():
            groups[key] = []
            for status in statuses:
                groups[key] += await ali.orders(f"{starts[key]} 00:00:00", end_time, status)
    except (AliExpressError, httpx.HTTPError) as e:
        log.error("فشل جلب الطلبات: %s", e)
        await alert_ali(e)
        await wait.edit_text(f"❌ فشل جلب الإحصائيات:\n<code>{html.escape(str(e))}</code>",
                             parse_mode=ParseMode.HTML)
        return

    lines = ["📊 <b>إحصائيات الإحالة</b>", ""]
    for days in STATS_PERIODS:
        lines += _stats_block(days, groups, last)
        lines.append("")
    lines.append("<i>الفترات بتوقيت المحيط الهادئ وبتأخير يومين، مثل لوحة Portals. "
                 "كل فترة تشمل الفترة الأقصر منها.</i>")
    await wait.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def not_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text("هذا بوت خاص.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    log.exception("خطأ غير متوقع", exc_info=err)
    # انقطاع مؤقت في الاتصال بتلغرام: يعيد البوت المحاولة وحده، ولن يصل التنبيه أصلاً
    if isinstance(err, NetworkError) and not isinstance(err, Conflict):
        return
    if isinstance(err, Conflict):
        title = "نسختان من البوت تعملان في الوقت نفسه (على Railway وعلى الحاسوب مثلاً)"
    else:
        title = "خطأ غير متوقع في البوت"
    await alert("unexpected:" + type(err).__name__, title, f"{type(err).__name__}: {err}")


def main():
    global _tg_bot
    # بايثون 3.14 لم يعد ينشئ حلقة أحداث تلقائياً، فننشئها بأنفسنا
    asyncio.set_event_loop(asyncio.new_event_loop())

    app = Application.builder().token(config.BOT_TOKEN).build()
    _tg_bot = app.bot
    owner = filters.User(user_id=config.OWNER_ID)

    app.add_handler(CommandHandler("start", start, filters=owner))
    app.add_handler(CommandHandler("stats", stats, filters=owner))
    app.add_handler(MessageHandler(owner & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                   handle_message))
    app.add_handler(MessageHandler(~owner, not_owner))
    app.add_error_handler(on_error)

    log.info("البوت يعمل...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
