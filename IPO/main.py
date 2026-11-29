"""
NSE Newly Listed IPO Tracker
----------------------------
Fetches recently listed IPOs from NSE's public endpoints, classifies them as
Mainline or SME, and shows for each:
    Listing Date | IPO Price | Current Price | % Change | Market Cap

Data sources (unofficial endpoints used by nseindia.com itself):
    /api/public-past-issues   -> IPOs that have closed/listed (price, dates, series)
    /api/quote-equity         -> live price, issued shares (for market cap), series

NOTE: Field names can change without notice. Run with --debug to dump the raw
JSON of the first record and adjust the candidate key lists below if needed.

Install: pip install requests
Usage:
    python main.py                  # IPOs listed in last 90 days
    python main.py --days 30        # last 30 days
    python main.py --csv ipo.csv    # also save to CSV
    python main.py --debug
"""

import argparse
import csv
import re
import sys
import time
from datetime import datetime, timedelta

import requests

BASE = "https://www.nseindia.com"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{BASE}/market-data/all-upcoming-issues-ipo",
}

# Candidate keys (NSE field names vary between endpoints / over time)
K_SYMBOL = ("symbol", "Symbol")
K_NAME = ("companyName", "company", "name", "issuerName")
K_SERIES = ("series", "securityType", "issueType", "category")
K_LIST_DATE = ("listingDate", "dateOfListing", "listing_date")
K_ISSUE_PRICE = ("issuePrice", "finalIssuePrice", "cutOffPrice", "issue_price")
K_PRICE_BAND = ("priceBand", "issuePriceBand", "price_band")

DATE_FORMATS = ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d/%m/%Y",
                "%Y-%m-%dT%H:%M:%S", "%d-%b-%Y %H:%M:%S")


# ---------------- helpers ----------------

def pick(rec: dict, keys, default=None):
    for k in keys:
        v = rec.get(k)
        if v not in (None, "", "-"):
            return v
    return default


def to_float(v):
    """Parse numbers like '1,234.50', 'Rs. 120', '100 - 105' (takes upper bound)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    nums = re.findall(r"\d[\d,]*\.?\d*", str(v))
    if not nums:
        return None
    return float(nums[-1].replace(",", ""))


def parse_date(v):
    if not v:
        return None
    s = str(v).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def fmt_cr(rupees):
    """Format rupees as Crore."""
    if rupees is None:
        return "N/A"
    return f"{rupees / 1e7:,.2f} Cr"


# ---------------- NSE access ----------------

def get_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    # Warm-up to obtain cookies (NSE rejects cookie-less API calls)
    s.get(BASE, timeout=15)
    s.get(f"{BASE}/market-data/all-upcoming-issues-ipo", timeout=15)
    return s


def api_get(session, path, params=None, retries=3):
    last = None
    for attempt in range(retries):
        try:
            r = session.get(f"{BASE}{path}", params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
        time.sleep(1.5 * (attempt + 1))
    print(f"[warn] {path} failed: {last}", file=sys.stderr)
    return None


def fetch_past_issues(session, days):
    end = datetime.now()
    start = end - timedelta(days=days + 30)  # listing happens ~3 days after close
    data = api_get(session, "/api/public-past-issues", {
        "from_date": start.strftime("%d-%m-%Y"),
        "to_date": end.strftime("%d-%m-%Y"),
    })
    if data is None:
        return []
    return data if isinstance(data, list) else data.get("data", [])


def fetch_quote(session, symbol):
    return api_get(session, "/api/quote-equity", {"symbol": symbol}) or {}


# ---------------- classification & enrichment ----------------

def classify(series_hint, quote):
    """Return 'SME' or 'Mainline'."""
    blob = " ".join(str(x) for x in (
        series_hint,
        quote.get("metadata", {}).get("series"),
        quote.get("info", {}).get("industry"),
        quote.get("securityInfo", {}).get("tradingSegment"),
    ) if x).upper()
    series = str(quote.get("metadata", {}).get("series", "")).upper()
    if "SME" in blob or series in ("SM", "ST", "SZ", "SO"):
        return "SME"
    return "Mainline"


def build_row(session, rec, debug=False):
    symbol = pick(rec, K_SYMBOL)
    if not symbol:
        return None
    quote = fetch_quote(session, symbol)
    if debug and not quote:
        print(f"[debug] no quote for {symbol}", file=sys.stderr)

    price_info = quote.get("priceInfo", {})
    current = to_float(price_info.get("lastPrice"))
    issue_price = to_float(pick(rec, K_ISSUE_PRICE)) or to_float(pick(rec, K_PRICE_BAND))

    # Listing date: from the issue record, else quote's listing date
    list_dt = parse_date(pick(rec, K_LIST_DATE)) or \
        parse_date(quote.get("info", {}).get("listingDate")) or \
        parse_date(quote.get("metadata", {}).get("listingDate"))

    shares = to_float(quote.get("securityInfo", {}).get("issuedSize"))
    mcap = current * shares if current and shares else None

    change = None
    if current and issue_price:
        change = (current - issue_price) / issue_price * 100

    return {
        "Type": classify(pick(rec, K_SERIES), quote),
        "Symbol": symbol,
        "Company": pick(rec, K_NAME, quote.get("info", {}).get("companyName", "")),
        "Listing Date": list_dt,
        "IPO Price": issue_price,
        "Current Price": current,
        "Change %": change,
        "Market Cap": mcap,
    }


# ---------------- output ----------------

def print_table(title, rows):
    print(f"\n=== {title} ({len(rows)}) ===")
    if not rows:
        print("  (none)")
        return
    hdr = f"{'Symbol':<14}{'Company':<30}{'Listed':<13}{'IPO ₹':>10}{'CMP ₹':>11}{'Chg %':>9}{'Mkt Cap':>16}"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        d = r["Listing Date"].strftime("%d-%b-%Y") if r["Listing Date"] else "N/A"
        ip = f"{r['IPO Price']:.2f}" if r["IPO Price"] else "N/A"
        cp = f"{r['Current Price']:.2f}" if r["Current Price"] else "N/A"
        ch = f"{r['Change %']:+.2f}" if r["Change %"] is not None else "N/A"
        print(f"{r['Symbol']:<14}{str(r['Company'])[:28]:<30}{d:<13}{ip:>10}{cp:>11}{ch:>9}{fmt_cr(r['Market Cap']):>16}")


def save_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Type", "Symbol", "Company", "Listing Date", "IPO Price",
                    "Current Price", "Change %", "Market Cap (Cr)"])
        for r in rows:
            w.writerow([
                r["Type"], r["Symbol"], r["Company"],
                r["Listing Date"].strftime("%Y-%m-%d") if r["Listing Date"] else "",
                r["IPO Price"] or "", r["Current Price"] or "",
                f"{r['Change %']:.2f}" if r["Change %"] is not None else "",
                f"{r['Market Cap'] / 1e7:.2f}" if r["Market Cap"] else "",
            ])
    print(f"\nSaved {len(rows)} rows to {path}")


# ---------------- main ----------------

def main():
    ap = argparse.ArgumentParser(description="Newly listed NSE IPOs (Mainline vs SME)")
    ap.add_argument("--days", type=int, default=90, help="listed within last N days (default 90)")
    ap.add_argument("--csv", help="also write results to this CSV file")
    ap.add_argument("--debug", action="store_true", help="print first raw record")
    args = ap.parse_args()

    session = get_session()
    records = fetch_past_issues(session, args.days)
    if not records:
        print("No IPO records returned. Endpoint may have changed or NSE blocked the request.")
        return 1
    if args.debug:
        print("[debug] sample record:", records[0], file=sys.stderr)

    cutoff = datetime.now() - timedelta(days=args.days)
    rows, seen = [], set()
    for rec in records:
        sym = pick(rec, K_SYMBOL)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        row = build_row(session, rec, args.debug)
        if not row:
            continue
        # Keep only IPOs that have actually listed within the window
        if row["Current Price"] is None:
            continue
        if row["Listing Date"] and row["Listing Date"] < cutoff:
            continue
        rows.append(row)
        time.sleep(0.4)  # be polite to NSE

    rows.sort(key=lambda r: r["Listing Date"] or datetime.min, reverse=True)
    print_table("MAINLINE IPOs", [r for r in rows if r["Type"] == "Mainline"])
    print_table("SME IPOs", [r for r in rows if r["Type"] == "SME"])

    if args.csv:
        save_csv(args.csv, rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
