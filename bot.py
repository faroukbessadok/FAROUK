"""
بوت تلغرام شخصي لتوليد روابط الإحالة في علي إكسبرس.
"""
import asyncio
import html
import logging
import time

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
_CACHE_MAX = 500
_links_cache: dict[str, dict] = {}
_product_cache: dict[tuple, tuple[float, object]] = {}


# ================= جلب البيانات =================
def _trim_cache(cache: dict):
    while len(cache) >= _CACHE_MAX:
        cache.pop(next(iter(cache)))


async def get_links(pid: str) -> dict:
    if pid in _links_cache:
        return _links_cache[pid]
    sources = {key: tpl.format(id=pid) for key, (_, tpl) in config.LINK_TEMPLATES.items()}
    generated = await ali.generate_links(list(sources.values()))
    links = {key: generated.get(src) for key, src in sources.items()}
    _trim_cache(_links_cache)
    _links_cache[pid] = links
    return links


_fetch_errors: dict[tuple, str] = {}  # سبب آخر فشل لكل (منتج، دولة)


async def fetch_product(pid: str, country: str, currency: str | None = None):
    """يجلب تفاصيل المنتج لدولة معيّنة. إن فشل، يحاول دون تحديد الدولة،
    ويحفظ سبب الفشل ليظهر في البطاقة."""
    currency = currency or config.COUNTRIES[country]["currency"]
    key = (pid, country, currency)
    cached = _product_cache.get(key)
    if cached and time.time() - cached[0] < config.PRODUCT_CACHE_SECONDS:
        return cached[1]

    product, reason = None, None
    for ship_to in (country, None):
        try:
            product = await ali.product_details(pid, ship_to, currency, config.LANGUAGE)
        except (AliExpressError, httpx.HTTPError) as e:
            reason = str(e)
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
        _trim_cache(_product_cache)
        _product_cache[key] = (time.time(), product)
    else:
        _fetch_errors[key] = reason or "سبب غير معروف"
    return product


# ================= تنسيق البطاقة =================
def _num(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


LRM = "\u200e"  # علامة اتجاه تمنع انقلاب الأرقام والرموز داخل النص العربي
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


def build_card(pid: str, product, links: dict, country: str, title_max: int = 110,
               post: PostInfo | None = None) -> str:
    c = config.COUNTRIES[country]
    out = []

    # --- العنوان ---
    if product:
        title = (product.get("product_title") or "").strip()
        if len(title) > title_max:
            title = title[:title_max].rstrip() + "…"
        out.append(html.escape(title))
    else:
        out.append(f"🆔 المنتج: <code>{pid}</code>")
    out.append("")

    # --- الروابط ---
    cur = (product or {}).get("target_sale_price_currency") or c["currency"]
    sale = (product or {}).get("target_sale_price")
    from_post = bool(post and post.price is not None)
    if from_post:                       # السعر المكتوب في المنشور له الأولوية
        sale, cur = post.price, post.currency

    if post:                            # وضع المنشور: رابط واحد للدولة المذكورة
        label = config.LINK_TEMPLATES[post.link_key][0]
        out.append(f"🔗 <b>الرابط ({c['flag']} {c['name']}):</b>")
        out.append(f"<blockquote>{label}</blockquote>")
        out.append(links.get(post.link_key) or "غير متاح")
    else:
        out.append("🔗 <b>الروابط:</b>")
        for key, (label, _) in config.LINK_TEMPLATES.items():
            out.append(f"<blockquote>{label}</blockquote>")
            out.append(links.get(key) or "غير متاح")

    price_lines = []
    if sale is not None:
        note = " (من المنشور)" if from_post else ""
        price_lines.append(f"💰 السعر{note}: <b>{_fmt_price(sale, cur)}</b>")
        dzd = _fmt_dzd(sale, cur)
        if dzd:
            price_lines.append(f"🇩🇿 بالدينار: <b>{dzd}</b>")

    # --- معلومات المنتج ---
    if product:
        info = [f"📊 <b>معلومات المنتج</b> ({c['flag']} {c['name']})"]
        info.extend(price_lines)
        if product.get("_generic_price") and not from_post:
            info.append("<i>(سعر عام، تعذّر جلبه لهذه الدولة تحديداً)</i>")

        if product.get("lastest_volume"):
            info.append(f"🛒 المبيعات: {_ltr(product['lastest_volume'])}")
        if product.get("evaluate_rate"):
            info.append(f"⭐ التقييمات الإيجابية: {_ltr(product['evaluate_rate'])}")

        rate = _num(str(product.get("commission_rate") or "").rstrip("%"))
        if rate:
            line = f"💵 عمولتك: {_ltr(f'{rate:g}%')}"
            if _num(sale):
                line += f" ≈ {_fmt_price(_num(sale) * rate / 100, cur)}"
            info.append(line)

        shop = product.get("shop_name")
        if shop:
            shop_url = product.get("shop_url")
            shop_txt = html.escape(shop)
            if shop_url:
                shop_txt = f'<a href="{html.escape(shop_url)}">{shop_txt}</a>'
            info.append(f"🏪 المتجر: {shop_txt}")

        out.append("")
        out.append("<blockquote>" + "\n".join(info) + "</blockquote>")
    elif from_post:
        out.append("")
        out.append("<blockquote>" + "\n".join(price_lines) + "</blockquote>")
    else:
        out.append("")
        reason = _fetch_errors.get((pid, country, c["currency"]), "سبب غير معروف")
        out.append(
            f"⚠️ تعذّر جلب السعر إلى {c['flag']} {c['name']}.\n"
            f"السبب: <code>{html.escape(reason[:200])}</code>"
        )

    return "\n".join(out)


def card_for_photo(pid, product, links, country, post=None) -> str | None:
    """نسخة البطاقة التي تتسع لتعليق الصورة (1024 حرفاً)، أو None إن لم تتسع."""
    for title_max in (110, 60, 30):
        text = build_card(pid, product, links, country, title_max, post)
        if len(text) <= CAPTION_LIMIT:
            return text
    return None


def card_keyboard(pid: str, current: str, product=None) -> InlineKeyboardMarkup:
    flags = [
        InlineKeyboardButton(("✅" if code == current else "") + c["flag"],
                             callback_data=f"c|{pid}|{code}")
        for code, c in config.COUNTRIES.items()
    ]
    second = [InlineKeyboardButton("📊 قارن الأسعار في كل الدول", callback_data=f"p|{pid}")]
    return InlineKeyboardMarkup([flags, second])


# ================= إرسال البطاقة وتحديثها =================
async def send_card(msg: Message, pid: str, product, links: dict, country: str,
                    post: PostInfo | None = None):
    markup = None if post else card_keyboard(pid, country, product)
    image = product.get("product_main_image_url") if product else None
    if image:
        caption = card_for_photo(pid, product, links, country, post)
        if caption:
            try:
                await msg.reply_photo(image, caption=caption, parse_mode=ParseMode.HTML,
                                      reply_markup=markup)
                return
            except BadRequest as e:
                log.warning("تعذر إرسال الصورة: %s", e)
    await msg.reply_text(build_card(pid, product, links, country, post=post),
                         parse_mode=ParseMode.HTML, reply_markup=markup,
                         disable_web_page_preview=True)


async def edit_card(q, pid: str, product, links: dict, country: str):
    markup = card_keyboard(pid, country, product)
    try:
        if q.message.photo:
            caption = card_for_photo(pid, product, links, country)
            if caption is None:
                caption = build_card(pid, None, links, country)[:CAPTION_LIMIT]
            await q.edit_message_caption(caption=caption, parse_mode=ParseMode.HTML,
                                         reply_markup=markup)
        else:
            await q.edit_message_text(build_card(pid, product, links, country),
                                      parse_mode=ParseMode.HTML, reply_markup=markup,
                                      disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ================= المعالجات =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "أهلاً 👋\n"
        "أرسل لي رابط أي منتج من علي إكسبرس، أو حوّل لي منشوراً من قناة عروض، "
        "أو أرسل رقم المنتج وحده.\n\n"
        "سأعطيك كل روابط الإحالة مع السعر والعمولة ومعلومات المنتج.\n"
        "• أعلام الدول أسفل البطاقة: لعرض السعر عند الشحن إلى تلك الدولة.\n"
        "• زر «قارن الأسعار»: لمقارنة السعر في كل الدول بالدولار."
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
    # رابط وحده (أو نص بلا دولة ولم يُحوَّل من قناة): الطريقة العادية.
    post = parse_post(msg.text or msg.caption or "")
    forwarded = getattr(msg, "forward_origin", None) is not None
    if not (post.country or (forwarded and post.price is not None)):
        post = None
    country = (post.country if post and post.country else None) or config.DEFAULT_COUNTRY

    try:
        links = await get_links(pid)
    except (AliExpressError, httpx.HTTPError) as e:
        log.error("فشل توليد الروابط للمنتج %s: %s", pid, e)
        await wait.edit_text(f"❌ فشل توليد روابط الإحالة:\n<code>{html.escape(str(e))}</code>",
                             parse_mode=ParseMode.HTML)
        return
    product = await fetch_product(pid, country)

    await wait.delete()
    await send_card(msg, pid, product, links, country, post)


async def _owner_only(q) -> bool:
    if q.from_user.id != config.OWNER_ID:
        await q.answer("غير مسموح.", show_alert=True)
        return False
    return True


async def on_country(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await _owner_only(q):
        return
    _, pid, country = q.data.split("|")
    await q.answer(f"جارٍ جلب السعر إلى {config.COUNTRIES[country]['name']}...")
    try:
        links = await get_links(pid)
    except (AliExpressError, httpx.HTTPError) as e:
        await q.answer(f"خطأ: {e}", show_alert=True)
        return
    product = await fetch_product(pid, country)
    await edit_card(q, pid, product, links, country)


async def on_compare(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await _owner_only(q):
        return
    _, pid = q.data.split("|")
    await q.answer("جارٍ المقارنة... قد يستغرق ذلك بضع ثوانٍ")

    # نجلب السعر بالدولار في كل الدول حتى تكون المقارنة عادلة
    prices = {}
    for code in config.COUNTRIES:
        p = await fetch_product(pid, code, "USD")
        prices[code] = _num(p.get("target_sale_price")) if p else None

    available = {k: v for k, v in prices.items() if v is not None}
    cheapest = min(available, key=available.get) if available else None

    lines = ["📊 <b>مقارنة الأسعار بالدولار</b>", ""]
    for code, price in prices.items():
        c = config.COUNTRIES[code]
        if price is None:
            lines.append(f"{c['flag']} {c['name']}: غير متاح")
        else:
            mark = " ✅ الأرخص" if code == cheapest and len(available) > 1 else ""
            dzd = _fmt_dzd(price, "USD")
            lines.append(f"{c['flag']} {c['name']}: <b>{_fmt_price(price, "USD")}</b> ≈ {dzd}{mark}")
    lines.append("")
    lines.append("<i>السعر قبل خصم العملات والكوبونات، ودون الشحن إن لم يكن مجانياً.</i>")

    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def not_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text("هذا بوت خاص.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("خطأ غير متوقع", exc_info=context.error)


def main():
    # بايثون 3.14 لم يعد ينشئ حلقة أحداث تلقائياً، فننشئها بأنفسنا
    asyncio.set_event_loop(asyncio.new_event_loop())

    app = Application.builder().token(config.BOT_TOKEN).build()
    owner = filters.User(user_id=config.OWNER_ID)

    app.add_handler(CommandHandler("start", start, filters=owner))
    app.add_handler(MessageHandler(owner & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                   handle_message))
    app.add_handler(CallbackQueryHandler(on_country, pattern=r"^c\|"))
    app.add_handler(CallbackQueryHandler(on_compare, pattern=r"^p\|"))
    app.add_handler(MessageHandler(~owner, not_owner))
    app.add_error_handler(on_error)

    log.info("البوت يعمل...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
