import hashlib
import random
import re
import statistics
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

# Единый паттерн для извлечения чисел из текста/атрибутов:
# 1) Сокращения вида 2.5к / 2,5k (без пробела перед к/k, чтобы не цеплять предлог "к")
# 2) Числа с разделителями тысяч: 2 500, 2,500, 2.500, 10 000
# 3) Обычные целые числа: 2500
_QUANTITY_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?P<knum>\d+(?:[.,]\d+)?)[kк](?![a-zа-яё\d])"
    r"|(?P<grouped>\d{1,3}(?:[\s\u00a0\u2009\u202f.,]\d{3})+)(?!\d)"
    r"|(?P<plain>\d+)(?!\d)"
    r")",
    re.IGNORECASE,
)


class FetchError(Exception):
    """Ошибка загрузки страницы FunPay (сеть, бан, капча)."""


@dataclass
class Lot:
    lot_id: str
    title: str
    price: float
    currency: str
    url: str
    seller: str
    online: bool
    server: str
    columns: list[str] = field(default_factory=list)
    filter_attrs: dict[str, str] = field(default_factory=dict)
    stock: Optional[int] = None


@dataclass
class PageData:
    lots: list[Lot]
    available_filters: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Deal:
    lot: Lot
    discount_pct: float


@dataclass
class AnalysisResult:
    total_lots: int
    valid_count: int
    median_price: float
    currency: str
    deals: list[Deal]
    cheapest: list[Lot] = field(default_factory=list)
    amount_match_source: str = ""


def normalize_text(text: str) -> str:
    return (
        text.lower()
        .replace("ё", "е")
        .replace("\xa0", " ")
        .replace("\u2009", " ")
        .replace("\u202f", " ")
    )


def extract_quantities(text: str) -> set[int]:
    """Извлекает все целые количества из строки (поддерживает 2500, 2 500, 2.500, 2.5к)."""
    result: set[int] = set()
    if not text:
        return result

    for match in _QUANTITY_RE.finditer(text):
        knum = match.group("knum")
        grouped = match.group("grouped")
        plain = match.group("plain")

        if knum:
            try:
                val = int(round(float(knum.replace(",", ".")) * 1000))
                if val > 0:
                    result.add(val)
            except ValueError:
                pass
        elif grouped:
            digits = re.sub(r"\D", "", grouped)
            if digits:
                result.add(int(digits))
        elif plain:
            result.add(int(plain))

    return result


def parse_amount_spec(raw: str) -> Optional[tuple[int, int]]:
    """
    Парсит настройку количества:
    - "2500" -> (2500, 2500)
    - "2 500" / "2.5к" -> (2500, 2500)
    - "2000-3000" -> (2000, 3000)
    - "" / "off" -> None
    """
    cleaned = raw.strip().lower()
    if not cleaned or cleaned in ("off", "нет", "выкл", "-", "0"):
        return None

    range_match = re.fullmatch(
        r"(\d[\d\s\u00a0]*)\s*[-–—]\s*(\d[\d\s\u00a0]*)", cleaned
    )
    if range_match:
        low = int(re.sub(r"\D", "", range_match.group(1)))
        high = int(re.sub(r"\D", "", range_match.group(2)))
        if low <= 0 or high <= 0:
            raise ValueError("Числа должны быть больше 0")
        return (min(low, high), max(low, high))

    nums = extract_quantities(cleaned)
    if len(nums) == 1:
        val = next(iter(nums))
        if val > 0:
            return (val, val)

    raise ValueError("Укажи число (например 2500) или диапазон (например 2000-3000).")


def _extract_lot_id(full_url: str) -> str:
    parsed = urlparse(full_url)
    qs = parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0]
    return hashlib.md5(full_url.encode("utf-8")).hexdigest()[:12]


def _parse_price(price_el) -> tuple[Optional[float], str]:
    if not price_el:
        return None, "₽"

    raw_text = price_el.get_text(" ", strip=True)
    currency = "₽"
    for sym in ("₽", "$", "€", "₴", "₸"):
        if sym in raw_text:
            currency = sym
            break

    data_s = price_el.get("data-s")
    if data_s:
        try:
            return float(str(data_s).replace(",", ".").strip()), currency
        except ValueError:
            pass

    cleaned = raw_text.replace(" ", "").replace("\xa0", "").replace(",", ".")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        return None, currency
    return float(match.group(0)), currency


def _parse_stock(amount_el) -> Optional[int]:
    if not amount_el:
        return None

    data_s = amount_el.get("data-s")
    if data_s:
        try:
            return int(float(str(data_s).replace(",", ".").strip()))
        except ValueError:
            pass

    nums = extract_quantities(amount_el.get_text(" ", strip=True))
    return max(nums) if nums else None


def _parse_page_filters(
    soup: BeautifulSoup,
) -> tuple[dict[str, dict[str, str]], dict[str, str], dict[str, list[str]]]:
    """Читает выпадающие фильтры FunPay на странице раздела."""
    attr_value_map: dict[str, dict[str, str]] = {}
    attr_label_map: dict[str, str] = {}
    available_filters: dict[str, list[str]] = {}

    filter_root = soup.select_one(".showcase-filters") or soup
    for select in filter_root.select("select"):
        name = (select.get("name") or "").strip()
        if not name:
            continue

        attr_key = f"data-{name}" if not name.startswith("data-") else name

        label = name
        value_map: dict[str, str] = {}
        options_list: list[str] = []

        for opt in select.select("option"):
            val = (opt.get("value") or "").strip()
            text = opt.get_text(" ", strip=True)
            if not val:
                if text:
                    label = text
                continue
            if text:
                value_map[val] = text
                options_list.append(text)

        if value_map:
            attr_value_map[attr_key] = value_map
            attr_label_map[attr_key] = label
            available_filters[label] = options_list

    return attr_value_map, attr_label_map, available_filters


def parse_funpay_html(html_text: str) -> PageData:
    soup = BeautifulSoup(html_text, "html.parser")
    attr_value_map, attr_label_map, available_filters = _parse_page_filters(soup)

    cards = soup.select("a.tc-item")
    lots: list[Lot] = []

    ignored_classes = {"tc-price", "tc-user", "tc-desc", "tc-amount"}

    for card in cards:
        href = card.get("href")
        if not href:
            continue

        full_url = urljoin("https://funpay.com", href)
        lot_id = _extract_lot_id(full_url)

        price_el = card.select_one(".tc-price")
        price, currency = _parse_price(price_el)
        if price is None or price <= 0:
            continue

        desc_el = card.select_one(".tc-desc-text")
        title = desc_el.get_text(" ", strip=True) if desc_el else "Без описания"

        seller_el = card.select_one(".media-user-name")
        seller = seller_el.get_text(" ", strip=True) if seller_el else "Неизвестно"

        server_el = card.select_one(".tc-server")
        server = server_el.get_text(" ", strip=True) if server_el else ""

        amount_el = card.select_one(".tc-amount")
        stock = _parse_stock(amount_el)

        online = card.get("data-online") == "1"

        columns: list[str] = []
        for child in card.find_all("div", recursive=False):
            cls_list = set(child.get("class") or [])
            if cls_list & ignored_classes:
                continue
            col_text = child.get_text(" ", strip=True)
            if col_text and col_text not in columns:
                columns.append(col_text)

        filter_attrs: dict[str, str] = {}
        for attr_name, raw_val in card.attrs.items():
            if not (
                attr_name.startswith("data-f-")
                or attr_name in ("data-server", "data-side")
            ):
                continue
            val_str = " ".join(raw_val) if isinstance(raw_val, list) else str(raw_val)
            val_str = val_str.strip()
            if not val_str:
                continue

            pretty_label = attr_label_map.get(attr_name, attr_name.removeprefix("data-"))
            pretty_val = attr_value_map.get(attr_name, {}).get(val_str, val_str)
            filter_attrs[pretty_label] = pretty_val

        lots.append(
            Lot(
                lot_id=lot_id,
                title=title,
                price=price,
                currency=currency,
                url=full_url,
                seller=seller,
                online=online,
                server=server,
                columns=columns,
                filter_attrs=filter_attrs,
                stock=stock,
            )
        )

    return PageData(lots=lots, available_filters=available_filters)


async def fetch_page(url: str, proxy: Optional[str] = None) -> PageData:
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.7,en;q=0.6",
        "Referer": "https://funpay.com/",
        "Cache-Control": "no-cache",
    }

    client_kwargs = {
        "headers": headers,
        "timeout": 20.0,
        "follow_redirects": True,
    }
    if proxy:
        client_kwargs["proxy"] = proxy

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise FetchError(f"Сетевая ошибка: {exc}") from exc

    if resp.status_code in (403, 429, 503):
        raise FetchError(
            f"FunPay ограничил доступ (HTTP {resp.status_code}). "
            "Увеличь паузу или добавь прокси."
        )
    if resp.status_code != 200:
        raise FetchError(f"Неожиданный статус ответа: HTTP {resp.status_code}")

    html_text = resp.text
    if "Just a moment..." in html_text or "cf-browser-verification" in html_text:
        raise FetchError("Сработала защита Cloudflare / капча.")

    return parse_funpay_html(html_text)


def _lot_searchable_text(lot: Lot) -> str:
    parts = [lot.title, lot.server]
    parts.extend(lot.columns)
    parts.extend(lot.filter_attrs.values())
    return normalize_text(" ".join(p for p in parts if p))


def _lot_structured_quantities(lot: Lot) -> set[int]:
    """Числа из колонок и фильтров FunPay (без .tc-amount 'Наличие' и описания)."""
    parts = list(lot.columns) + list(lot.filter_attrs.values())
    if lot.server:
        parts.append(lot.server)
    return extract_quantities(" ".join(parts))


def _matches_keywords(haystack: str, keyword_groups: list[list[str]]) -> bool:
    """
    Логика И между группами (через запятую) и ИЛИ внутри группы (через |).
    Пример: "звезд|stars, подарком" -> (звезд ИЛИ stars) И подарком.
    """
    for group in keyword_groups:
        if not any(term in haystack for term in group):
            return False
    return True


def _matches_range(nums: set[int], low: int, high: int) -> bool:
    return any(low <= n <= high for n in nums)


def analyze_lots(
    lots: list[Lot],
    min_price: float,
    discount_percent: float,
    keywords_raw: str = "",
    exclude_raw: str = "",
    amount_raw: str = "",
    min_stock: int = 0,
    only_online: bool = False,
) -> AnalysisResult:
    keyword_groups: list[list[str]] = []
    for raw_group in keywords_raw.split(","):
        alts = [normalize_text(p.strip()) for p in raw_group.split("|") if p.strip()]
        if alts:
            keyword_groups.append(alts)

    exclude_words = [
        normalize_text(k.strip())
        for k in exclude_raw.split(",")
        if k.strip()
    ]

    try:
        amount_range = parse_amount_spec(amount_raw)
    except ValueError:
        amount_range = None

    # Шаг 1: базовые фильтры
    base_filtered: list[Lot] = []
    for lot in lots:
        if lot.price < min_price:
            continue
        if only_online and not lot.online:
            continue
        if min_stock > 0 and (lot.stock is None or lot.stock < min_stock):
            continue

        haystack = _lot_searchable_text(lot)
        if keyword_groups and not _matches_keywords(haystack, keyword_groups):
            continue
        if exclude_words and any(ex in haystack for ex in exclude_words):
            continue

        base_filtered.append(lot)

    # Шаг 2: фильтр по количеству/номиналу в лоте (например, 2500 звёзд)
    # Приоритет у структурированных фильтров/колонок FunPay, чтобы не цеплять
    # спам в описаниях вида "50 звёзд (есть 2500 в профиле)".
    amount_match_source = ""
    if amount_range is not None:
        low, high = amount_range
        structured_matches = [
            lot
            for lot in base_filtered
            if _matches_range(_lot_structured_quantities(lot), low, high)
        ]
        if structured_matches:
            filtered = structured_matches
            amount_match_source = "колонки/фильтры FunPay"
        else:
            filtered = [
                lot
                for lot in base_filtered
                if _matches_range(extract_quantities(lot.title), low, high)
            ]
            amount_match_source = "описание лота"
    else:
        filtered = base_filtered

    currency = filtered[0].currency if filtered else (lots[0].currency if lots else "₽")
    cheapest = sorted(filtered, key=lambda item: item.price)[:5]

    if len(filtered) < 3:
        return AnalysisResult(
            total_lots=len(lots),
            valid_count=len(filtered),
            median_price=0.0,
            currency=currency,
            deals=[],
            cheapest=cheapest,
            amount_match_source=amount_match_source,
        )

    prices = [lot.price for lot in filtered]
    median_price = float(statistics.median(prices))
    threshold_price = median_price * (1.0 - discount_percent / 100.0)

    deals: list[Deal] = []
    for lot in filtered:
        if lot.price <= threshold_price:
            discount_pct = (1.0 - lot.price / median_price) * 100.0
            deals.append(Deal(lot=lot, discount_pct=discount_pct))

    deals.sort(key=lambda d: d.lot.price)

    return AnalysisResult(
        total_lots=len(lots),
        valid_count=len(filtered),
        median_price=median_price,
        currency=currency,
        deals=deals,
        cheapest=cheapest,
        amount_match_source=amount_match_source,
    )
