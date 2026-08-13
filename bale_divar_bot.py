"""ربات پایش آگهی‌های دیوار قم برای بله.

توکن را فقط از متغیر محیطی BALE_BOT_TOKEN بخوانید.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
LOGGER = logging.getLogger("bale-divar-bot")

BALE_API = os.getenv("BALE_API", "https://tapi.bale.ai")
TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("متغیر محیطی BALE_BOT_TOKEN تنظیم نشده است.")

SCRAPE_INTERVAL = int(os.getenv("SCRAPE_INTERVAL_SECONDS", "1800"))
BELOW_MARKET_RATIO = float(os.getenv("BELOW_MARKET_RATIO", "0.85"))
MAX_LISTINGS_PER_CATEGORY = int(os.getenv("MAX_LISTINGS_PER_CATEGORY", "80"))
STATE_FILE = Path(os.getenv("STATE_FILE", "subscribers.json"))

DEFAULT_URLS = {
    "املاک فروش": "https://divar.ir/s/qom/buy-apartment",
    "املاک اجاره": "https://divar.ir/s/qom/rent-apartment",
    "خودرو": "https://divar.ir/s/qom/car",
}


def parse_int(value: str | None) -> int | None:
    if not value:
        return None
    normalized = str(value).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٬", "0123456789,"))
    digits = re.sub(r"[^0-9]", "", normalized.replace(",", ""))
    return int(digits) if digits else None


def parse_float(value: str | None) -> float | None:
    if not value:
        return None
    normalized = str(value).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٫", "0123456789."))
    match = re.search(r"[0-9]+(?:\.[0-9]+)?", normalized)
    return float(match.group()) if match else None


def money_text(amount: float | int | None) -> str:
    if amount is None:
        return "نامشخص"
    return f"{int(amount):,} تومان"


@dataclass
class Listing:
    category: str
    title: str
    url: str
    price: float | None = None
    area: float | None = None
    price_per_sqm: float | None = None
    fingerprint: str = ""


def load_subscribers() -> set[str]:
    try:
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set()


def save_subscribers(subscribers: set[str]) -> None:
    STATE_FILE.write_text(json.dumps(sorted(subscribers), ensure_ascii=False, indent=2), encoding="utf-8")


class BaleClient:
    def __init__(self, token: str):
        self.base = f"{BALE_API}/bot{token}"
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 bale-divar-monitor/1.0"})

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 45) -> Any:
        response = self.session.post(f"{self.base}/{method}", json=payload or {}, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError(f"Bale API error in {method}: {data}")
        return data.get("result")

    def send(self, chat_id: str | int, text: str) -> None:
        self.call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=30)

    def updates(self, offset: int | None) -> list[dict[str, Any]]:
        payload = {"timeout": 35, "limit": 100}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=45) or []


class DivarScraper:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": os.getenv(
                "SCRAPER_USER_AGENT",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            )
        })
        self.urls = self._urls_from_env()

    @staticmethod
    def _urls_from_env() -> dict[str, str]:
        raw = os.getenv("DIVAR_URLS", "").strip()
        if not raw:
            return DEFAULT_URLS
        result: dict[str, str] = {}
        for part in raw.split(","):
            if "=" in part:
                name, url = part.split("=", 1)
                result[name.strip()] = url.strip()
        return result or DEFAULT_URLS

    def scrape_category(self, category: str, url: str) -> list[Listing]:
        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()
        except requests.RequestException as exc:
            LOGGER.warning("خطا در دریافت %s: %s", url, exc)
            return []

        soup = BeautifulSoup(response.text, "html.parser")
        listings: list[Listing] = []
        seen: set[str] = set()

        # Divar ممکن است بخشی از داده‌ها را در JSON-LD یا داده‌های HTML قرار دهد.
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.get_text())
            except json.JSONDecodeError:
                continue
            objects = payload if isinstance(payload, list) else [payload]
            for obj in objects:
                if not isinstance(obj, dict):
                    continue
                item_url = obj.get("url")
                title = obj.get("name") or obj.get("headline")
                if item_url and title:
                    listings.append(Listing(category, str(title), urljoin("https://divar.ir", item_url)))

        # استخراج عمومی لینک آگهی‌ها؛ برای تغییرات فرانت‌اند مقاوم‌تر از selector واحد است.
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href"))
            if "/v/" not in href:
                continue
            item_url = urljoin("https://divar.ir", href.split("?")[0])
            title = " ".join(anchor.get_text(" ", strip=True).split())
            if not title or item_url in seen:
                continue
            seen.add(item_url)
            parent_text = " ".join(anchor.parent.get_text(" ", strip=True).split())[:1000]
            text = f"{title} {parent_text}"
            price = self._extract_price(text)
            area = self._extract_area(text)
            listings.append(Listing(category, title[:180], item_url, price, area))
            if len(listings) >= MAX_LISTINGS_PER_CATEGORY:
                break

        unique: dict[str, Listing] = {}
        for item in listings:
            item.fingerprint = item.url or f"{item.category}:{item.title}"
            if item.fingerprint not in unique:
                unique[item.fingerprint] = item
        return list(unique.values())

    @staticmethod
    def _extract_price(text: str) -> float | None:
        if "رایگان" in text:
            return 0
        patterns = [
            r"(?:قیمت|فروش|اجاره)[^۰-۹0-9]{0,15}([۰-۹0-9][۰-۹0-9,٬.]*)\s*(?:تومان|میلیون|میلیارد)?",
            r"([۰-۹0-9][۰-۹0-9,٬.]*)\s*(?:تومان|میلیون|میلیارد)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.I)
            if not match:
                continue
            amount = parse_float(match.group(1))
            suffix = match.group(0)
            if amount is None:
                continue
            if "میلیارد" in suffix:
                amount *= 1_000_000_000
            elif "میلیون" in suffix:
                amount *= 1_000_000
            return amount
        return None

    @staticmethod
    def _extract_area(text: str) -> float | None:
        match = re.search(r"([۰-۹0-9]+(?:[٫.]?[۰-۹0-9]+)?)\s*(?:متر|متری|m²|m2)", text, re.I)
        return parse_float(match.group(1)) if match else None

    def scrape_all(self) -> list[Listing]:
        all_items: list[Listing] = []
        for category, url in self.urls.items():
            all_items.extend(self.scrape_category(category, url))
        return all_items


def enrich_and_select(listings: list[Listing]) -> tuple[list[Listing], dict[str, float]]:
    groups: dict[str, list[Listing]] = {}
    for item in listings:
        if item.price and item.price > 0:
            if item.area and item.area > 0:
                item.price_per_sqm = item.price / item.area
            groups.setdefault(item.category, []).append(item)
    benchmarks: dict[str, float] = {}
    deals: list[Listing] = []
    for category, items in groups.items():
        values = [i.price_per_sqm if i.price_per_sqm else i.price for i in items]
        if len(values) < 3:
            continue
        benchmark = float(median(values))
        benchmarks[category] = benchmark
        for item in items:
            comparable = item.price_per_sqm if item.price_per_sqm else item.price
            if comparable and comparable < benchmark * BELOW_MARKET_RATIO:
                deals.append(item)
    return deals, benchmarks


def listing_message(item: Listing, benchmark: float | None) -> str:
    metric = money_text(item.price_per_sqm) + " به ازای هر مترمربع" if item.price_per_sqm else money_text(item.price)
    benchmark_text = money_text(benchmark) if benchmark else "نامشخص"
    return (
        "معامله احتمالی زیر قیمت بازار در قم\n\n"
        f"دسته: {item.category}\n"
        f"عنوان: {item.title}\n"
        f"قیمت کل: {money_text(item.price)}\n"
        f"متراژ: {item.area or 'نامشخص'} متر\n"
        f"شاخص قیمت: {metric}\n"
        f"میانه بازار این دسته: {benchmark_text}\n"
        f"آستانه تشخیص: کمتر از {int(BELOW_MARKET_RATIO * 100)}٪ میانه\n\n"
        f"لینک آگهی: {item.url}\n\n"
        "توجه: این پیام صرفاً یک فیلتر آماری است؛ آگهی و اطلاعات آن را پیش از معامله بررسی کنید."
    )


def command_text(text: str) -> str:
    return text.split()[0].split("@")[0].lower() if text else ""


def main() -> None:
    client = BaleClient(TOKEN)
    scraper = DivarScraper()
    subscribers = load_subscribers()
    subscribers_lock = threading.Lock()
    stats = {"last_run": None, "last_count": 0, "last_deals": 0, "runs": 0}
    sent_fingerprints: set[str] = set()

    def send_to(chat_id: str | int, text: str) -> None:
        try:
            client.send(chat_id, text)
        except Exception:
            LOGGER.exception("ارسال پیام ناموفق بود")

    def scraper_loop() -> None:
        while True:
            started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            listings = scraper.scrape_all()
            deals, benchmarks = enrich_and_select(listings)
            fresh_deals = [d for d in deals if d.fingerprint not in sent_fingerprints]
            for item in fresh_deals:
                sent_fingerprints.add(item.fingerprint)
                with subscribers_lock:
                    targets = list(subscribers)
                for chat_id in targets:
                    send_to(chat_id, listing_message(item, benchmarks.get(item.category)))
            stats.update({"last_run": started, "last_count": len(listings), "last_deals": len(fresh_deals), "runs": stats["runs"] + 1})
            LOGGER.info("پایش انجام شد: %s آگهی، %s مورد جدید", len(listings), len(fresh_deals))
            time.sleep(SCRAPE_INTERVAL)

    threading.Thread(target=scraper_loop, daemon=True, name="divar-scraper").start()
    offset: int | None = None
    while True:
        try:
            for update in client.updates(offset):
                offset = int(update["update_id"]) + 1
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                chat_id = chat.get("id")
                text = (message.get("text") or "").strip()
                if chat_id is None:
                    continue
                command = command_text(text)
                if command == "/start":
                    with subscribers_lock:
                        subscribers.add(str(chat_id))
                        save_subscribers(subscribers)
                    send_to(chat_id, "سلام! ربات پایش آگهی‌های دیوار قم فعال شد. آگهی‌های احتمالی زیر قیمت بازار هر ۳۰ دقیقه برای شما ارسال می‌شوند.\n\nدستورات: /status و /settings")
                elif command == "/status":
                    send_to(chat_id, f"وضعیت ربات\n\nآخرین پایش: {stats['last_run'] or 'هنوز اجرا نشده'}\nتعداد آگهی آخرین دور: {stats['last_count']}\nمعاملات جدید ارسال‌شده: {stats['last_deals']}\nتعداد کل اجراها: {stats['runs']}\nدوره پایش: {SCRAPE_INTERVAL // 60} دقیقه")
                elif command == "/settings":
                    send_to(chat_id, f"تنظیمات فعلی\n\nشهر: قم\nدسته‌ها: فروش ملک، اجاره ملک، خودرو\nآستانه زیر قیمت: کمتر از {int(BELOW_MARKET_RATIO * 100)}٪ میانه بازار\nدوره پایش: {SCRAPE_INTERVAL // 60} دقیقه\nوضعیت دریافت پیام: فعال")
                elif text:
                    send_to(chat_id, "دستور شناخته نشد. از /start، /status یا /settings استفاده کنید.")
        except Exception:
            LOGGER.exception("خطا در حلقه دریافت پیام؛ ۱۰ ثانیه بعد تلاش مجدد می‌شود")
            time.sleep(10)


if __name__ == "__main__":
    main()
