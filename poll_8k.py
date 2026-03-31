"""
poll_8k.py — Polls SEC EDGAR for new 8-K filings every 10 minutes.
For each new filing, fetches the filing index and primary document to
extract disclosed Items and Exhibits.

SEC fair-access policy requires a descriptive User-Agent header.
Update USER_AGENT below with your name and email before running.
"""

import argparse
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser

# ---------------------------------------------------------------------------
# Signal tier config
# ---------------------------------------------------------------------------

ITEM_TIERS: dict[str, int] = {
    # Tier 1 — highest signal
    "1.03": 1, "1.05": 1, "2.06": 1, "3.01": 1, "4.02": 1, "5.01": 1,
    # Tier 2 — high value
    "1.01": 2, "1.02": 2, "2.01": 2, "2.02": 2, "2.03": 2, "2.05": 2, "5.02": 2,
    # Tier 3 — low signal / noise (everything else defaults here too)
    "3.02": 3, "3.03": 3, "4.01": 3, "5.03": 3, "5.04": 3, "5.05": 3,
    "5.06": 3, "5.07": 3, "5.08": 3, "6.01": 3, "7.01": 3, "8.01": 3, "9.01": 3,
}

MIN_TIER: int = 2  # overridden by --all flag at startup

FEED_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=8-K&dateb=&owner=include&count=40"
    "&search_text=&output=atom"
)
USER_AGENT = "Soham Jain sohamsjain@gmail.com"  # <-- update with your info
POLL_INTERVAL = 600  # seconds (10 minutes)

ATOM_NS = "http://www.w3.org/2005/Atom"
EDGAR_BASE = "https://www.sec.gov"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

# ---------------------------------------------------------------------------
# ANSI colour helpers
# ---------------------------------------------------------------------------

RESET  = "\033[0m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
WHITE  = "\033[97m"
BGREEN = "\033[1;92m"   # bold bright green
BCYAN  = "\033[1;96m"   # bold bright cyan
BYELLOW= "\033[1;93m"   # bold bright yellow


def _c(code: str, text: str) -> str:
    return f"{code}{text}{RESET}"


# ---------------------------------------------------------------------------
# Feed fetching & parsing
# ---------------------------------------------------------------------------

def fetch_url(url: str, retries: int = 3, base_timeout: int = 45) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_exc: Exception = RuntimeError("no attempts made")
    for attempt in range(retries):
        timeout = base_timeout + attempt * 20  # 45s, 65s, 85s
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(2 ** attempt)  # 1s, 2s before retries 2 and 3
    raise last_exc


def fetch_feed() -> ET.Element:
    return ET.fromstring(fetch_url(FEED_URL))


def _clean_title(raw: str) -> str:
    """Strip the EDGAR boilerplate from entry titles.

    Input:  '8-K - Acme Corp (0001234567) (Filer)'
    Output: 'Acme Corp'
    """
    title = re.sub(r"^8-K\s*[-–]\s*", "", raw, flags=re.IGNORECASE)
    title = re.sub(r"\s*\(\d{10}\)\s*\(\w+\)\s*$", "", title).strip()
    return title


def parse_entries(root: ET.Element) -> list[dict]:
    entries = []
    for entry in root.findall(f"{{{ATOM_NS}}}entry"):
        entry_id = (entry.findtext(f"{{{ATOM_NS}}}id") or "").strip()
        title    = _clean_title((entry.findtext(f"{{{ATOM_NS}}}title") or "").strip())
        updated  = (entry.findtext(f"{{{ATOM_NS}}}updated") or "").strip()
        link_el  = entry.find(f"{{{ATOM_NS}}}link")
        url      = link_el.get("href", "") if link_el is not None else ""

        # CIK from the filing URL: .../edgar/data/<CIK>/...
        cik = ""
        for i, part in enumerate(url.split("/")):
            if part == "data" and i + 1 < len(url.split("/")):
                cik = url.split("/")[i + 1]
                break

        entries.append({"id": entry_id, "title": title, "updated": updated,
                        "url": url, "cik": cik})
    return entries


# ---------------------------------------------------------------------------
# Filing detail: index + primary document
# ---------------------------------------------------------------------------

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return "\n".join(self._parts)


def strip_html(html_str: str) -> str:
    stripper = _HTMLStripper()
    stripper.feed(html_str)
    return stripper.get_text()


def parse_index_documents(index_html: str) -> list[dict]:
    docs = []
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", index_html, re.DOTALL | re.IGNORECASE)
    for row in rows:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
        if len(cells) < 4:
            continue
        href_match = re.search(r'href="([^"]+)"', cells[2], re.IGNORECASE)
        if not href_match:
            continue
        href = href_match.group(1)
        doc_url  = href if href.startswith("http") else EDGAR_BASE + href
        doc_type = strip_html(cells[3]).strip()
        desc     = strip_html(cells[1]).strip()
        docs.append({"type": doc_type, "description": desc, "url": doc_url})
    return docs


def parse_exhibits(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d["type"].upper().startswith("EX-")]


def extract_items(plain_text: str) -> list[dict]:
    matches = re.findall(
        r"(?i)item\s+(\d+\.\d+)[.\-\u2013\u2014\s]+([^\n]{0,120})",
        plain_text,
    )
    seen: set[str] = set()
    items = []
    for number, title in matches:
        if number not in seen:
            seen.add(number)
            items.append({"number": number, "title": title.strip(" .-–—")})
    return items


def fetch_filing_detail(index_url: str) -> dict:
    if not index_url:
        return {"items": [], "exhibits": []}

    try:
        index_html = fetch_url(index_url).decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"  {_c(DIM, f'[index error: {exc}]')}")
        return {"items": [], "exhibits": []}

    docs     = parse_index_documents(index_html)
    exhibits = parse_exhibits(docs)

    primary_url = next((d["url"] for d in docs if d["type"].upper() == "8-K"), "")
    # Unwrap EDGAR inline XBRL viewer: /ix?doc=/Archives/...
    if "/ix?doc=" in primary_url:
        primary_url = EDGAR_BASE + primary_url.split("/ix?doc=")[1]

    items: list[dict] = []
    if primary_url:
        time.sleep(0.1)  # SEC fair-access: be polite between requests
        try:
            plain = strip_html(fetch_url(primary_url).decode("utf-8", errors="replace"))
            items = extract_items(plain)
        except Exception as exc:
            print(f"  {_c(DIM, f'[doc error: {exc}]')}")

    return {"items": items, "exhibits": exhibits}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

_SEP = _c(DIM, "─" * 68)

# Known Item descriptions (SEC standard)
_ITEM_LABELS: dict[str, str] = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership",
    "1.04": "Mine Safety — Reporting of Shutdowns and Patterns of Violations",
    "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.02": "Results of Operations and Financial Condition",
    "2.03": "Creation of a Direct Financial Obligation",
    "2.04": "Triggering Events That Accelerate or Increase a Direct Financial Obligation",
    "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments",
    "3.01": "Notice of Delisting or Failure to Satisfy a Continued Listing Rule",
    "3.02": "Unregistered Sales of Equity Securities",
    "3.03": "Material Modification to Rights of Security Holders",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements",
    "5.01": "Changes in Control of Registrant",
    "5.02": "Departure of Directors or Certain Officers; Election of Directors",
    "5.03": "Amendments to Articles of Incorporation or Bylaws",
    "5.04": "Temporary Suspension of Trading Under Registrant's Employee Benefit Plans",
    "5.05": "Amendments to the Registrant's Code of Ethics",
    "5.06": "Change in Shell Company Status",
    "5.07": "Submission of Matters to a Vote of Security Holders",
    "5.08": "Shareholder Director Nominations",
    "6.01": "ABS Informational and Computational Material",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
    "9.01": "Financial Statements and Exhibits",
}

# Short category tags for each Item number
_ITEM_CATEGORIES: dict[str, str] = {
    "1.01": "Contract",
    "1.02": "Contract Ended",
    "1.03": "Bankruptcy",
    "1.04": "Mine Safety",
    "2.01": "Asset Deal",
    "2.02": "Earnings",
    "2.03": "New Debt",
    "2.04": "Debt Acceleration",
    "2.05": "Restructuring",
    "2.06": "Impairment",
    "3.01": "Delisting Risk",
    "3.02": "Unregistered Securities",
    "3.03": "Rights Modified",
    "4.01": "Auditor Change",
    "4.02": "Restatement",
    "5.01": "Change of Control",
    "5.02": "Leadership",
    "5.03": "Bylaws Change",
    "5.04": "Trading Suspension",
    "5.05": "Ethics Policy",
    "5.06": "Shell Company",
    "5.07": "Shareholder Vote",
    "5.08": "Director Nominations",
    "6.01": "ABS Material",
    "7.01": "Reg FD",
    "8.01": "Other",
    "9.01": "Financials",
}


def _fmt_filed(iso: str) -> str:
    """Convert ISO timestamp to a cleaner display string."""
    try:
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%b %d, %Y  %H:%M %Z").strip()
    except ValueError:
        return iso


def print_filing(filing: dict, ticker_map: dict[str, dict] | None = None) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    detail = fetch_filing_detail(filing["url"])

    best_tier = min(
        (ITEM_TIERS.get(item["number"], 3) for item in detail["items"]),
        default=3,
    )
    if best_tier > MIN_TIER:
        return

    padded_cik = filing["cik"].zfill(10)
    ticker_info = (ticker_map or {}).get(padded_cik)

    print(_SEP)
    print(
        f"  {_c(BGREEN, '● NEW 8-K')}  "
        f"{_c(DIM, now)}"
    )
    print(f"  {_c(BYELLOW, filing['title'])}")

    cik_part = f"{_c(DIM, 'CIK')} {_c(DIM, filing['cik'])}"
    if ticker_info and ticker_info["ticker"]:
        ticker_part = _c(BOLD + WHITE, ticker_info["ticker"])
        exchange_part = _c(DIM, ticker_info["exchange"]) if ticker_info["exchange"] else ""
        ticker_line = f"  {ticker_part}"
        if exchange_part:
            ticker_line += f"  {_c(DIM, '·')}  {exchange_part}"
        ticker_line += f"  {_c(DIM, '·')}  {cik_part}"
        print(ticker_line)
    else:
        print(f"  {cik_part}")
    print(
        f"  {_c(DIM, 'Filed')} {_c(WHITE, _fmt_filed(filing['updated']))}"
    )
    print(f"  {_c(DIM, filing['url'])}")

    if detail["items"]:
        print(f"\n  {_c(BCYAN, 'ITEMS DISCLOSED')}")
        for item in detail["items"]:
            category = _ITEM_CATEGORIES.get(item["number"], "")
            full_desc = _ITEM_LABELS.get(item["number"]) or item["title"]
            tag = _c(BYELLOW, f"{category:<20}") if category else _c(DIM, f"{'':20}")
            print(f"  {_c(DIM, '▸')} {_c(GREEN, item['number'])}  {tag}  {_c(DIM, full_desc)}")

    if detail["exhibits"]:
        # Filter out XBRL technical files for cleaner display
        human_exhibits = [
            e for e in detail["exhibits"]
            if not e["type"].upper().startswith("EX-101.")
            and not e["type"].upper().startswith("EX-104")
        ]
        if human_exhibits:
            print(f"\n  {_c(BCYAN, 'EXHIBITS')}")
            for ex in human_exhibits:
                desc = ex["description"] if ex["description"] and ex["description"] != ex["type"] else ""
                label = f"  {_c(DIM, '—')}  {desc}" if desc else ""
                print(f"  {_c(DIM, '▸')} {_c(CYAN, ex['type'])}{label}")
                print(f"    {_c(DIM, ex['url'])}")

    print()


# ---------------------------------------------------------------------------
# Ticker map
# ---------------------------------------------------------------------------

def load_ticker_map() -> dict[str, dict]:
    try:
        raw = json.loads(fetch_url(TICKERS_URL).decode("utf-8", errors="replace"))
        result: dict[str, dict] = {}
        for entry in raw.values():
            padded_cik = str(entry["cik_str"]).zfill(10)
            result[padded_cik] = {
                "ticker":   entry.get("ticker", ""),
                "name":     entry.get("title", ""),
                "exchange": entry.get("exchange", ""),
            }
        return result
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Seen-set persistence
# ---------------------------------------------------------------------------

SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")


def load_seen() -> set[str]:
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as fh:
            return set(json.load(fh))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return set()


def save_seen(seen: set[str]) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(list(seen), fh)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main() -> None:
    global MIN_TIER
    parser = argparse.ArgumentParser(description="SEC EDGAR 8-K Monitor")
    parser.add_argument("--all", action="store_true", help="show all filings including Tier 3 noise")
    args = parser.parse_args()
    if args.all:
        MIN_TIER = 3

    filter_label = "all filings" if MIN_TIER == 3 else "Tier 1–2 signals only"
    print(f"\n{_c(BOLD, '  SEC EDGAR 8-K Monitor')}"
          f"  {_c(DIM, f'· {filter_label} · polling every 10 min · Ctrl+C to stop')}\n")

    ticker_map = load_ticker_map()

    seen: set[str] = load_seen()
    try:
        root    = fetch_feed()
        entries = parse_entries(root)
        new_on_start = [e for e in entries if e["id"] not in seen]
        # Mark everything in the current feed as seen (even if filtered by tier)
        for e in entries:
            seen.add(e["id"])
        if new_on_start:
            print(_c(DIM, f"  {len(new_on_start)} unseen filings since last run — showing oldest first\n"))
            for filing in reversed(new_on_start):  # FIFO: oldest first
                print_filing(filing, ticker_map)
        else:
            print(_c(DIM, f"  No new filings since last run\n"))
        save_seen(seen)
        print(_c(DIM, "  ── watching for new filings ──\n"))
    except Exception as exc:
        print(f"ERROR during initial fetch: {exc}")

    while True:
        time.sleep(POLL_INTERVAL)
        try:
            root    = fetch_feed()
            entries = parse_entries(root)
        except Exception as exc:
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            print(f"{_c(DIM, ts)}  fetch error: {exc}")
            continue

        new_filings = [e for e in entries if e["id"] not in seen]
        for filing in reversed(new_filings):  # FIFO: oldest first
            print_filing(filing, ticker_map)
            seen.add(filing["id"])
            save_seen(seen)

        if not new_filings:
            ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
            print(_c(DIM, f"  {ts}  no new filings"), end="\r")


if __name__ == "__main__":
    main()
