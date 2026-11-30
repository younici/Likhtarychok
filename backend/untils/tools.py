import aiohttp
import asyncio
import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote
from bs4 import BeautifulSoup

from untils.variebles import QUEUE_LABELS

log = logging.getLogger(__name__)

SITE_URL = "https://www.ztoe.com.ua/unhooking-search.php"
SITE_URL_HTTP = "http://www.ztoe.com.ua/unhooking-search.php"
SLOTS_PER_DAY = 48
EXPECTED_QUEUES: frozenset[int] = frozenset(QUEUE_LABELS.keys())

_LABEL_RE = re.compile(r"^\s*([1-6])\.([12])\s*$")
_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_WHITE = {
    "",
    "#ffffff",
    "#fff",
    "white",
    "none",
    "transparent",
    "rgb(255, 255, 255)",
    "rgb(255,255,255)",
}

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Sticky source selection: when direct access to ztoe.com.ua is blocked/timed out
# from the server's datacenter IP, stay on the working fallback source and only
# re-probe direct access periodically.
DIRECT_RETRY_INTERVAL = 1800  # 30 minutes
_preferred_source: str | None = None
_last_direct_probe: float = 0.0

try:
    from zoneinfo import ZoneInfo
    _KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # tzdata may be missing on some hosts
    _KYIV_TZ = None


def today_str() -> str:
    """Current date in Kyiv as dd.mm.yyyy (format used on the ZTOE page)."""
    now = datetime.now(_KYIV_TZ) if _KYIV_TZ else datetime.now()
    return now.strftime("%d.%m.%Y")


def parse_date_str(raw: str | None) -> date | None:
    """Parse a dd.mm.yyyy date string into a datetime.date, or None if invalid."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.strptime(raw.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def tomorrow_str(today: str | None = None) -> str:
    """Tomorrow's date in Kyiv as dd.mm.yyyy (derived from today_str() when today is None)."""
    base_str = today or today_str()
    base_date = parse_date_str(base_str)
    if base_date is None:
        now = datetime.now(_KYIV_TZ) if _KYIV_TZ else datetime.now()
        base_date = now.date()
    return (base_date + timedelta(days=1)).strftime("%d.%m.%Y")


def is_complete_day(queues: dict | None) -> bool:
    """True iff all 12 expected queues are present with exactly 48 binary (0/1) slot entries."""
    if not isinstance(queues, dict):
        return False
    for code in EXPECTED_QUEUES:
        slots = queues.get(code)
        if slots is None:
            slots = queues.get(str(code))
        if not isinstance(slots, (list, tuple)) or len(slots) != SLOTS_PER_DAY:
            return False
        if not all(isinstance(v, int) and not isinstance(v, bool) and v in (0, 1) for v in slots):
            return False
    return True


def queue_to_index(n: int) -> int:
    """Переводит 11 -> 1, 12 -> 2, 21 -> 3 и т.д."""
    x = n // 10
    y = n % 10
    return (x - 1) * 2 + y


def index_to_queue(idx: int) -> int:
    y = 2 if idx % 2 == 0 else 1
    x = (idx - 1) // 2 + 1
    return x * 10 + y


def bias_from_index(idx: int) -> int:
    return 2 if idx % 2 == 0 else 3


def _build_sources() -> list[dict]:
    ts = int(time.time())
    base_headers = {
        "User-Agent": _BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    jina_headers = {
        "User-Agent": _BROWSER_UA,
        "X-Return-Format": "html",
        "X-No-Cache": "true",
    }
    jina_key = os.getenv("JINA_API_KEY", "").strip()
    if jina_key:
        jina_headers["Authorization"] = f"Bearer {jina_key}"

    sources: list[dict] = [
        {
            "name": "direct_https",
            "url": SITE_URL,
            "headers": base_headers,
            "encoding": None,
            "ssl": False,
            "connect_timeout": 5,
            "total_timeout": 10,
            "is_direct": True,
        },
        {
            "name": "direct_http",
            "url": SITE_URL_HTTP,
            "headers": base_headers,
            "encoding": None,
            "ssl": False,
            "connect_timeout": 4,
            "total_timeout": 8,
            "is_direct": True,
        },
    ]

    custom_proxy = os.getenv("ZTOE_PROXY_URL", "").strip()
    if custom_proxy:
        target = f"{SITE_URL}?t={ts}"
        if "{url}" in custom_proxy:
            proxy_url = custom_proxy.replace("{url}", quote(target, safe=""))
        else:
            proxy_url = f"{custom_proxy.rstrip('/')}/{target}"
        sources.append(
            {
                "name": "custom_proxy",
                "url": proxy_url,
                "headers": base_headers,
                "encoding": None,
                "ssl": True,
                "connect_timeout": 6,
                "total_timeout": 15,
                "is_direct": False,
            }
        )

    sources.extend(
        [
            {
                "name": "jina_https",
                "url": f"https://r.jina.ai/{SITE_URL}?t={ts}",
                "headers": jina_headers,
                "encoding": "utf-8",
                "ssl": True,
                "connect_timeout": 6,
                "total_timeout": 15,
                "is_direct": False,
            },
            {
                "name": "jina_http",
                "url": f"https://r.jina.ai/{SITE_URL_HTTP}?t={ts}",
                "headers": jina_headers,
                "encoding": "utf-8",
                "ssl": True,
                "connect_timeout": 6,
                "total_timeout": 15,
                "is_direct": False,
            },
        ]
    )

    return sources


def _ordered_sources() -> list[dict]:
    sources = _build_sources()
    if not _preferred_source:
        return sources

    now = time.monotonic()
    # Periodically re-probe direct sources in case connectivity recovered.
    if now - _last_direct_probe >= DIRECT_RETRY_INTERVAL:
        return sources

    preferred = [s for s in sources if s["name"] == _preferred_source]
    others = [s for s in sources if s["name"] != _preferred_source]
    return preferred + others


async def _fetch_source(source: dict) -> str | None:
    timeout = aiohttp.ClientTimeout(
        total=source["total_timeout"],
        connect=source["connect_timeout"],
        sock_connect=source["connect_timeout"],
    )
    connector = aiohttp.TCPConnector(ssl=source["ssl"])

    try:
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(source["url"], headers=source["headers"]) as resp:
                resp.raise_for_status()
                raw = await resp.read()
                encoding = source["encoding"] or resp.charset or "cp1251"
    except asyncio.TimeoutError:
        log.warning("ztoe fetch [%s]: timeout", source["name"])
        return None
    except aiohttp.ClientError as e:
        log.warning("ztoe fetch [%s]: client err: %r", source["name"], e)
        return None
    except Exception as e:
        log.warning("ztoe fetch [%s]: unexpected err: %r", source["name"], e)
        return None

    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("cp1251", errors="replace")


async def fetch_page() -> str | None:
    """Downloads the ZTOE schedule page (direct with proxy fallbacks). Returns HTML or None."""
    for source in _ordered_sources():
        html = await _fetch_source(source)
        if html:
            return html
    return None


def _cell_color(td) -> str:
    style = td.get("style") or ""
    for part in style.split(";"):
        part = part.strip()
        if part.lower().startswith("background"):
            if ":" not in part:
                return ""
            val = part.split(":", 1)[1].strip().lower()
            val = val.split("!")[0].strip()
            return val
    return ""


def _is_slot_cell(td) -> bool:
    # Slot cells always carry a background colour; spacer cells (width:3pt) don't.
    return "background" in (td.get("style") or "").lower()


def _row_cells(tr):
    return tr.find_all(["td", "th"], recursive=False) or tr.find_all(["td", "th"])


def _find_schedule_table(soup):
    """The innermost table that has rows labelled with subqueues (1.1 ... 6.2)."""
    def labelled_rows(table):
        count = 0
        for tr in table.find_all("tr"):
            if any(_LABEL_RE.match(td.get_text(strip=True)) for td in _row_cells(tr)):
                count += 1
        return count

    candidates = [t for t in soup.find_all("table") if labelled_rows(t) >= 12]
    for table in candidates:
        if not any(labelled_rows(inner) >= 12 for inner in table.find_all("table")):
            return table
    return candidates[0] if candidates else None


def _resolve_block_sizes(
    header_blocks: list[tuple[str | None, int]],
    total_slots: int,
) -> list[int | None]:
    num_days = len(header_blocks)
    colspans = [cs for _, cs in header_blocks]

    if all(cs == 0 for cs in colspans):
        if total_slots == 24 * num_days:
            return [24] * num_days
        if total_slots == 48 * num_days:
            return [48] * num_days
        return [48] * num_days

    if all(cs in (24, 48) for cs in colspans):
        return list(colspans)

    if all(cs not in (24, 48) for cs in colspans):
        if total_slots == 48 * num_days:
            return [48] * num_days
        if total_slots == 24 * num_days:
            return [24] * num_days

    sizes: list[int | None] = []
    for cs in colspans:
        if cs in (24, 48):
            sizes.append(cs)
        elif cs == 0:
            sizes.append(24 if (num_days == 1 and total_slots == 24) else 48)
        else:
            sizes.append(None)
    return sizes


def parse_schedule_days(html: str) -> dict[str, dict[int, list[int]]]:
    """
    Parses ALL day blocks from the ZTOE page keyed by their real dd.mm.yyyy date:
        {"dd.mm.yyyy": {11: [0/1 * 48], ..., 62: [...]}}
    24-hourly blocks are expanded to 48 half-hour slots. Malformed blocks are skipped.
    Returns {} when the schedule table or dates cannot be recognised.
    """
    if not html:
        return {}

    soup = BeautifulSoup(html, "html.parser")
    table = _find_schedule_table(soup)
    if table is None:
        log.error("ztoe parse: schedule table not found")
        return {}

    # Dates in the header (one per day block of 48 or 24 slots).
    # Keep the last header row that contains dates so any banner row above is ignored.
    header_blocks: list[tuple[str | None, int]] = []
    for tr in table.find_all("tr"):
        cells = _row_cells(tr)
        if any(_LABEL_RE.match(td.get_text(strip=True)) for td in cells):
            break
        row_blocks: list[tuple[str | None, int]] = []
        for td in cells:
            m = _DATE_RE.search(td.get_text(strip=True))
            if m:
                raw_date = m.group(0)
                valid_date = raw_date if parse_date_str(raw_date) is not None else None
                try:
                    cs = int(td.get("colspan") or 0)
                except (TypeError, ValueError):
                    cs = 0
                row_blocks.append((valid_date, cs))
        if row_blocks:
            header_blocks = row_blocks

    if not header_blocks:
        log.warning("ztoe parse: no dates found in schedule table header")
        return {}

    num_days = len(header_blocks)
    all_colspans_missing = all(cs == 0 for _, cs in header_blocks)
    days: dict[str, dict[int, list[int]]] = {}

    for tr in table.find_all("tr"):
        cells = _row_cells(tr)
        label_pos = None
        code = None
        for i, td in enumerate(cells):
            m = _LABEL_RE.match(td.get_text(strip=True))
            if m:
                label_pos = i
                code = int(m.group(1)) * 10 + int(m.group(2))
        if label_pos is None or code is None:
            continue

        slots = [td for td in cells[label_pos + 1:] if _is_slot_cell(td)]
        block_sizes = _resolve_block_sizes(header_blocks, len(slots))

        offset = 0
        for day_idx, ((day_date, raw_cs), expected) in enumerate(zip(header_blocks, block_sizes)):
            if expected is None:
                log.warning(
                    "ztoe parse: queue %s day %s has invalid block colspan=%s (total_slots=%s)",
                    code,
                    day_date,
                    raw_cs,
                    len(slots),
                )
                offset += max(0, raw_cs)
                continue

            if day_idx == num_days - 1:
                day_slots = slots[offset:]
                if all_colspans_missing and len(day_slots) == 24:
                    expected = 24
            else:
                day_slots = slots[offset : offset + expected]

            offset += expected

            if len(day_slots) != expected:
                log.warning(
                    "ztoe parse: queue %s day %s has %s slot cells, expected %s",
                    code,
                    day_date,
                    len(day_slots),
                    expected,
                )
                continue

            if day_date is None:
                continue

            parsed_row = [0 if _cell_color(td) in _WHITE else 1 for td in day_slots]
            if expected == 24:
                parsed_row = [v for v in parsed_row for _ in range(2)]

            if len(parsed_row) != SLOTS_PER_DAY:
                continue

            days.setdefault(day_date, {})[code] = parsed_row

    if not days:
        log.error("ztoe parse: no queues parsed")
        return {}

    return days


def filter_valid_days(
    raw_days: dict[str, dict[int, list[int]]] | None,
    today: str | None = None,
) -> dict[str, dict[int, list[int]]]:
    """
    Filter parsed schedule days to safe, valid dates:
    - today: accepted if present with at least one valid 48-slot queue
    - tomorrow (today + 1 in Europe/Kyiv): accepted ONLY if all 12 queues
      parsed to exactly 48 slots; otherwise omitted.
    Any other date is ignored.
    """
    if not raw_days:
        return {}

    today_key = today or today_str()
    tomorrow_key = tomorrow_str(today_key)
    valid: dict[str, dict[int, list[int]]] = {}

    if today_key in raw_days:
        today_queues = {
            int(k): [1 if s else 0 for s in v]
            for k, v in raw_days[today_key].items()
            if isinstance(v, (list, tuple)) and len(v) == SLOTS_PER_DAY
        }
        if today_queues:
            valid[today_key] = today_queues

    if tomorrow_key in raw_days:
        tomorrow_queues = {
            int(k): [1 if s else 0 for s in v]
            for k, v in raw_days[tomorrow_key].items()
            if isinstance(v, (list, tuple)) and len(v) == SLOTS_PER_DAY
        }
        if is_complete_day(tomorrow_queues):
            valid[tomorrow_key] = tomorrow_queues
        else:
            log.warning(
                "ztoe parse: omitting incomplete tomorrow (%s) schedule (%d/12 queues)",
                tomorrow_key,
                len(tomorrow_queues),
            )

    ignored = [d for d in raw_days.keys() if d not in (today_key, tomorrow_key)]
    if ignored:
        log.warning(
            "ztoe parse: ignoring unexpected schedule date(s) %s (today=%s, tomorrow=%s)",
            ignored,
            today_key,
            tomorrow_key,
        )

    return valid


def parse_schedule(html: str, target_date: str | None = None) -> dict | None:
    """
    Parses the ZTOE page for `target_date` (default: today in Europe/Kyiv) into
        {"date": "dd.mm.yyyy", "queues": {11: [0/1 * 48], ..., 62: [...]}}
    Returns None when the schedule table can't be recognised OR when `target_date`
    is not present on the page (never falls back to another day's data).
    """
    days = parse_schedule_days(html)
    if not days:
        return None

    requested = target_date or today_str()
    queues = days.get(requested)
    if not queues:
        log.warning(
            "ztoe parse: page has schedule for %s, requested %s — refusing fallback to another day",
            list(days.keys()),
            requested,
        )
        return None

    return {"date": requested, "queues": queues}


async def get_schedule() -> dict | None:
    """Fetches and parses the ZTOE schedule (today + valid tomorrow) with automatic fallbacks."""
    global _preferred_source, _last_direct_probe

    today_key = today_str()

    for source in _ordered_sources():
        if source["is_direct"]:
            _last_direct_probe = time.monotonic()

        html = await _fetch_source(source)
        if not html:
            continue

        try:
            raw_days = await asyncio.to_thread(parse_schedule_days, html)
        except Exception as e:
            log.error("ztoe parse error [%s]: %r", source["name"], e)
            raw_days = {}

        valid_days = filter_valid_days(raw_days, today=today_key)
        if valid_days:
            today_queues = valid_days.get(today_key, {})
            parsed = {
                "date": today_key if today_queues else None,
                "queues": today_queues,
                "days": valid_days,
            }
            if _preferred_source != source["name"]:
                log.info(
                    "ztoe schedule loaded via [%s] (days=%s, today_queues=%d)",
                    source["name"],
                    list(valid_days.keys()),
                    len(today_queues),
                )
            _preferred_source = source["name"]
            return parsed

        log.warning(
            "ztoe fetch [%s]: response did not contain a valid schedule for today/tomorrow (found=%s)",
            source["name"],
            list(raw_days.keys()),
        )

    log.error("ztoe fetch: all schedule sources failed")
    return None
