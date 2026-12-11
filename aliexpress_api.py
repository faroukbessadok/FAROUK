"""
عميل الواجهة البرمجية الرسمية لبرنامج الإحالة في علي إكسبرس (AliExpress Open Platform).
"""
import asyncio
import hashlib
import hmac
import logging
import time

import httpx

API_URL = "https://api-sg.aliexpress.com/sync"
log = logging.getLogger(__name__)


class AliExpressError(Exception):
    """خطأ أعادته واجهة علي إكسبرس."""


class AliExpressClient:
    def __init__(self, app_key: str, app_secret: str, tracking_id: str):
        self.app_key = app_key
        self.app_secret = app_secret
        self.tracking_id = tracking_id
        self._http = httpx.AsyncClient(timeout=20)
        self._lock = asyncio.Lock()  # حتى لا يُرسل طلبان في اللحظة نفسها
        self._min_interval = 1.1  # ثوانٍ بين كل طلبين
        self._last_call = 0.0

    # ---------- التوقيع والاتصال ----------
    def _sign(self, params: dict) -> str:
        base = "".join(f"{k}{params[k]}" for k in sorted(params))
        return hmac.new(
            self.app_secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256
        ).hexdigest().upper()

    async def _call(self, method: str, **business_params) -> dict:
        """ينظّم الطلبات: طلب واحد كل ثانية تقريباً، ويعيد المحاولة إن تجاوزنا الحد."""
        async with self._lock:
            for attempt in range(4):
                wait = self._min_interval - (time.monotonic() - self._last_call)
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    return await self._raw_call(method, **business_params)
                except AliExpressError as e:
                    if "ApiCallLimit" not in str(e) or attempt == 3:
                        raise
                    log.info("تجاوزنا حد الطلبات، إعادة المحاولة بعد ثانية...")
                    await asyncio.sleep(1.2)
                finally:
                    self._last_call = time.monotonic()

    async def _raw_call(self, method: str, **business_params) -> dict:
        params = {
            "app_key": self.app_key,
            "method": method,
            "sign_method": "sha256",
            "timestamp": str(int(time.time() * 1000)),
        }
        params.update({k: str(v) for k, v in business_params.items() if v is not None})
        params["sign"] = self._sign(params)

        resp = await self._http.post(API_URL, data=params)
        resp.raise_for_status()
        data = resp.json()

        if "error_response" in data:
            err = data["error_response"]
            raise AliExpressError(f"{err.get('code')}: {err.get('msg')}")

        key = method.replace(".", "_") + "_response"
        result = data.get(key, {}).get("resp_result", {})
        if str(result.get("resp_code")) != "200":
            raise AliExpressError(f"{result.get('resp_code')}: {result.get('resp_msg')}")
        return result.get("result") or {}

    # ---------- توليد روابط الإحالة ----------
    async def generate_links(self, urls: list[str]) -> dict[str, str]:
        """يحوّل قائمة روابط إلى روابط إحالة. يعيد قاموساً: الرابط الأصلي -> رابط الإحالة."""
        result = await self._call(
            "aliexpress.affiliate.link.generate",
            promotion_link_type=0,
            source_values=",".join(urls),
            tracking_id=self.tracking_id,
        )
        items = result.get("promotion_links", {}).get("promotion_link", []) or []

        links = {
            it.get("source_value"): it.get("promotion_link")
            for it in items
            if it.get("promotion_link")
        }
        # إن لم تتطابق الروابط الأصلية حرفياً (قد تعيدها الواجهة بصيغة مختلفة قليلاً)
        # وكان العدد مساوياً، نربطها بالترتيب.
        if any(u not in links for u in urls) and len(items) == len(urls):
            links = {u: it.get("promotion_link") for u, it in zip(urls, items)}
        return links

    # ---------- تفاصيل المنتج ----------
    async def product_details(self, product_id: str, country: str, currency: str, language: str):
        """يجلب تفاصيل المنتج وسعره لدولة شحن معيّنة. يعيد None إن لم يكن المنتج متاحاً."""
        result = await self._call(
            "aliexpress.affiliate.productdetail.get",
            product_ids=product_id,
            country=country,
            target_currency=currency,
            target_language=language,
            tracking_id=self.tracking_id,
        )
        products = result.get("products", {}).get("product", []) or []
        return products[0] if products else None

    # ---------- الطلبات والعمولات ----------
    async def orders(self, start_time: str, end_time: str, status: str) -> list[dict]:
        """كل طلبات الإحالة بحالة معيّنة بين وقتين (بصيغة yyyy-MM-dd HH:mm:ss).
        المبالغ في النتيجة بالسنت."""
        result_orders, page = [], 1
        while True:
            try:
                result = await self._call(
                    "aliexpress.affiliate.order.list",
                    start_time=start_time, end_time=end_time, status=status,
                    page_no=page, page_size=50,
                )
            except AliExpressError as e:
                if str(e).startswith("405"):  # 405 تعني: لا توجد طلبات
                    break
                raise
            result_orders.extend((result.get("orders") or {}).get("order") or [])
            if page >= int(result.get("total_page_no") or 1):
                break
            page += 1
        return result_orders

    async def close(self):
        await self._http.aclose()
