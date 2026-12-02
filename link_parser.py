"""
استخراج رقم المنتج من أي صيغة: رابط طويل، رابط مختصر، نص مشاركة من التطبيق، أو الرقم وحده.
"""
import re
from urllib.parse import unquote

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)

# يلتقط الروابط مع https:// أو بدونها (قنوات العروض تكتب غالباً s.click.aliexpress.com/e/... بلا بادئة)
URL_RE = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)*aliexpress\.[a-z.]{2,6}/[^\s<>\"'()\[\]]+"
    r"|https?://[^\s<>\"'()\[\]]+",
    re.IGNORECASE,
)


def find_urls(text: str) -> list[str]:
    """يعيد روابط علي إكسبرس فقط، مرتبة وبلا تكرار، مع إضافة https:// إن غابت."""
    urls = []
    for raw in URL_RE.findall(text):
        url = raw.rstrip(".,;:!?…")
        if not url.lower().startswith("http"):
            url = "https://" + url
        host = url.split("/")[2].lower()
        if "aliexpress" in host and url not in urls:
            urls.append(url)
    return urls
ID_PATTERNS = [
    re.compile(r"/item/(?:[^/?#]*/)?(\d{8,})\.html"),
    re.compile(r"/i/(\d{8,})\.html"),
    re.compile(r"productIds?=(\d{8,})"),
    re.compile(r"x_object_id[=:](\d{8,})"),
    re.compile(r"[?&]itemId=(\d{8,})"),
]
BODY_PATTERN = re.compile(r'"productId"\s*:\s*"?(\d{8,})')


def find_id(text: str):
    """يبحث عن رقم المنتج في نص، مع فك الترميز حتى ثلاث مرات (للروابط المتداخلة)."""
    for _ in range(3):
        for pattern in ID_PATTERNS:
            m = pattern.search(text)
            if m:
                return m.group(1)
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return None


async def extract_product_id(text: str, http: httpx.AsyncClient):
    text = (text or "").strip()
    if not text:
        return None

    # الرقم وحده
    if text.isdigit() and len(text) >= 8:
        return text

    urls = find_urls(text)

    # 1) رابط يحتوي الرقم مباشرة
    for url in urls:
        pid = find_id(url)
        if pid:
            return pid

    # 2) رابط مختصر: نتبع التحويلات حتى الصفحة النهائية
    for url in urls:
        try:
            resp = await http.get(url, follow_redirects=True)
        except httpx.HTTPError:
            continue
        for candidate in [str(h.url) for h in resp.history] + [str(resp.url)]:
            pid = find_id(candidate)
            if pid:
                return pid
        m = BODY_PATTERN.search(resp.text[:300_000])
        if m:
            return m.group(1)

    return None
