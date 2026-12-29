#!/usr/bin/env python3
"""
What share of US companies listed on US stock exchanges are unprofitable?

Approach (agreed with Joe, Dec 2026)
------------------------------------
Universe
  * Securities listed on Nasdaq, NYSE, NYSE American, NYSE Arca, Cboe BZX and IEX,
    taken from Nasdaq Trader's official symbol directory files.
  * Common stock of operating companies only. Excluded: ETFs, test issues,
    warrants, units, rights, preferred shares, notes/debentures, depositary
    shares (ADRs), and closed-end funds (they don't file 10-K/10-Q).
  * US companies only: the company must file 10-K / 10-Q reports with the SEC
    (foreign private issuers file 20-F / 40-F and are dropped) AND have its
    business address in a US state or DC.
  * SPACs / blank-check shells (SIC code 6770) are excluded.
  * Each company counted once, even if it has several share classes.

Profit definition
  * Trailing-twelve-month (TTM) GAAP net income attributable to the company
    (us-gaap:NetIncomeLoss, falling back to ProfitLoss). Below zero = unprofitable.
  * TTM operating income (us-gaap:OperatingIncomeLoss) is saved alongside.

Missing / stale data
  * No usable XBRL net income, or latest period ending more than ~15 months ago
    -> status "no_data". Reported separately and excluded from the percentages.

Market cap (optional, needs `pip install yfinance`)
  * Shares outstanding from the SEC cover-page fact (dei:EntityCommonStockSharesOutstanding)
    multiplied by the latest close price from Yahoo Finance.

Data sources (all free, no API key)
  * https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt and otherlisted.txt
  * https://www.sec.gov/files/company_tickers_exchange.json
  * https://data.sec.gov/submissions/CIK##########.json
  * https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json

Usage
-----
  pip install requests pandas yfinance        # yfinance is optional
  export EDGAR_USER_AGENT="shakeout-breakout you@example.com"  # SEC requires this
  python3 unprofitable_us_stocks.py                 # full run (~20-30 min first time)
  python3 unprofitable_us_stocks.py --limit 50      # quick test on 50 companies
  python3 unprofitable_us_stocks.py --no-market-cap # skip Yahoo prices

SEC responses are cached in ~/.cache/sec_edgar, so a re-run (or a resumed run after
an interruption) is fast. Delete the folder, or pass --refresh, to re-download.

Outputs (in --out folder, default ./output next to this script)
  * companies.csv  - one row per company with its numbers and classification
  * summary.csv    - % unprofitable overall and by exchange, sector, market cap
  * summary printed to the screen
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

# The SEC asks every automated client to identify itself with a name and email.
# Set the EDGAR_USER_AGENT environment variable (SEC_USER_AGENT also works).
SEC_USER_AGENT = os.environ.get("EDGAR_USER_AGENT") or os.environ.get("SEC_USER_AGENT", "")
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = SCRIPT_DIR / "output"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "sec_edgar"   # outside the repo

SEC_MAX_REQUESTS_PER_SEC = 8          # SEC limit is 10; stay safely under it
STALE_AFTER_DAYS = 456                # ~15 months
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

OTHER_EXCHANGE_CODES = {
    "A": "NYSE American",
    "N": "NYSE",
    "P": "NYSE Arca",
    "Z": "Cboe BZX",
    "V": "IEX",
}

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO",
    "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA",
    "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
}

DOMESTIC_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "10-KT", "10-KT/A"}
FOREIGN_FORMS = {"20-F", "20-F/A", "40-F", "40-F/A"}
# US registration forms: an S-1 IPO, an S-11 REIT IPO, or a Form 10 spin-off.
US_REGISTRATION_FORMS = {"S-1", "S-1/A", "S-11", "S-11/A", "10-12B", "10-12B/A", "10-12G", "10-12G/A"}
FOREIGN_REGISTRATION_FORMS = {"F-1", "F-1/A", "F-4", "F-4/A"}
# Filings that mark the day a company starts trading (final IPO prospectus or spin-off Form 10).
LISTING_EVENT_FORMS = {"424B4", "424B1", "10-12B", "10-12B/A"}
TRACKED_FORMS = (DOMESTIC_FORMS | FOREIGN_FORMS | US_REGISTRATION_FORMS
                 | FOREIGN_REGISTRATION_FORMS | LISTING_EVENT_FORMS)
RECENT_LISTING_DAYS = 365
IMPLAUSIBLE_ABS_INCOME = 400e9   # flag any TTM income above $400B either way
OVERRIDES_FILE = SCRIPT_DIR / "ipo_overrides.csv"
SUBMISSIONS_TRIM_VERSION = 2

# Index membership, read from Wikipedia's constituent tables (kept current by
# editors and widely used as a free source). To pin a list instead, put a CSV
# with a "ticker" column at index_members/<key>.csv next to this script.
INDEXES = {
    "sp500": ("S&P 500", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
    "nasdaq100": ("Nasdaq-100", "https://en.wikipedia.org/wiki/Nasdaq-100"),
}
INDEX_DIR = SCRIPT_DIR / "index_members"
README_PATH = SCRIPT_DIR / "README.md"
RESULTS_START = "<!-- RESULTS:START -->"
RESULTS_END = "<!-- RESULTS:END -->"
FACTS_TRIM_VERSION = True

# Security names containing any of these are not plain common stock.
NON_COMMON_PATTERNS = re.compile(
    r"\b(?:warrants?|units?|rights?|preferred|preference|depositary|depository|"
    r"notes?\s+due|debentures?|senior\s+notes|subordinated|trust\s+preferred|"
    r"fixed[- ]to[- ]floating|perpetual|exchange[- ]traded|etf|etn|"
    r"closed[- ]end|income\s+fund|municipal|bond\s+fund)\b",
    re.IGNORECASE,
)
PERCENT_IN_NAME = re.compile(r"\d%")

NET_INCOME_CONCEPTS = ["NetIncomeLoss", "ProfitLoss",
                       "NetIncomeLossAvailableToCommonStockholdersBasic"]
OPERATING_INCOME_CONCEPTS = ["OperatingIncomeLoss"]

MARKET_CAP_BUCKETS = [  # (label, lower bound in USD)
    ("Mega (>$200B)", 200e9),
    ("Large ($10B-$200B)", 10e9),
    ("Mid ($2B-$10B)", 2e9),
    ("Small ($300M-$2B)", 300e6),
    ("Micro ($50M-$300M)", 50e6),
    ("Nano (<$50M)", 0),
]


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

class SecClient:
    """Rate-limited, cached client for SEC endpoints."""

    def __init__(self, user_agent: str, cache_dir: Path, refresh: bool = False):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent,
                                     "Accept-Encoding": "gzip, deflate"})
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.refresh = refresh
        self._min_interval = 1.0 / SEC_MAX_REQUESTS_PER_SEC
        self._last = 0.0

    def get_json(self, url: str, cache_name: str | None = None, trim=None, version=True):
        """GET a JSON document. If `trim` is given, only the trimmed version is
        cached (full SEC company files can be several MB each). A cache file
        trimmed by an older version of this script is downloaded again."""
        path = self.cache_dir / cache_name if cache_name else None
        if path and path.exists() and not self.refresh:
            try:
                data = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                data = "__bad__"
            if data != "__bad__":
                if not (trim and isinstance(data, dict)):
                    return data
                tag = data.get("_trimmed")
                if tag is not None and tag == version and type(tag) is type(version):
                    return data
                if not tag:
                    # Full file from an older run: shrink it in place.
                    data = trim(data)
                    self._write(path, data)
                    return data
                # Trimmed by an older version that dropped fields we now need.
        for attempt in range(5):
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.session.get(url, timeout=30)
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 404:
                data = None
                break
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt + 1)
                continue
            r.raise_for_status()
            data = r.json()
            break
        else:
            raise RuntimeError(f"Giving up on {url}")
        if trim and isinstance(data, dict):
            data = trim(data)
        if path:
            self._write(path, data)
        return data

    @staticmethod
    def _write(path: Path, data) -> None:
        try:
            path.write_text(json.dumps(data, separators=(",", ":")))
        except OSError as exc:  # e.g. disk full: keep going without caching
            print(f"     warning: could not cache {path.name} ({exc})")
            try:
                path.unlink()
            except OSError:
                pass


def trim_submissions(sub: dict) -> dict:
    """Keep only the profile fields this script uses."""
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate") or [""] * len(forms)
    events = [[f, d] for f, d in zip(forms, dates) if f in TRACKED_FORMS]
    return {
        "_trimmed": SUBMISSIONS_TRIM_VERSION,
        "name": sub.get("name"),
        "sic": sub.get("sic"),
        "sicDescription": sub.get("sicDescription"),
        "stateOfIncorporation": sub.get("stateOfIncorporation"),
        "addresses": {"business": (sub.get("addresses") or {}).get("business") or {}},
        "filings": {"recent": {"form": [e[0] for e in events],
                               "filingDate": [e[1] for e in events]}},
    }


def trim_facts(facts: dict) -> dict:
    """Keep only the XBRL concepts this script uses, and only the fields of
    each fact that it reads."""
    keep = {"start", "end", "val", "filed", "accn"}
    src = facts.get("facts") or {}
    out: dict = {"us-gaap": {}, "dei": {}}
    for concept in NET_INCOME_CONCEPTS + OPERATING_INCOME_CONCEPTS:
        units = (src.get("us-gaap", {}).get(concept) or {}).get("units", {})
        if "USD" in units:
            out["us-gaap"][concept] = {"units": {"USD": [
                {k: f[k] for k in keep if k in f} for f in units["USD"]]}}
    shares = (src.get("dei", {}).get("EntityCommonStockSharesOutstanding") or {}).get("units", {})
    if "shares" in shares:
        out["dei"]["EntityCommonStockSharesOutstanding"] = {"units": {"shares": [
            {k: f[k] for k in keep if k in f} for f in shares["shares"]]}}
    return {"_trimmed": FACTS_TRIM_VERSION, "facts": out}


def fetch_text(url: str, user_agent: str) -> str:
    r = requests.get(url, headers={"User-Agent": user_agent}, timeout=60)
    r.raise_for_status()
    return r.text


# --------------------------------------------------------------------------
# Step 1: listed universe
# --------------------------------------------------------------------------

def norm_ticker(t: str) -> str:
    return str(t).strip().upper().replace(".", "-").replace("/", "-").replace("$", "-P")


def load_listed_securities(user_agent: str) -> pd.DataFrame:
    """Every exchange-listed security from Nasdaq Trader, with flags."""
    def parse(text: str) -> pd.DataFrame:
        lines = [ln for ln in text.splitlines() if ln and not ln.startswith("File Creation Time")]
        return pd.read_csv(io.StringIO("\n".join(lines)), sep="|", dtype=str, keep_default_na=False)

    nas = parse(fetch_text(NASDAQ_LISTED_URL, user_agent))
    nas = pd.DataFrame({
        "ticker": nas["Symbol"],
        "security_name": nas["Security Name"],
        "exchange": "Nasdaq",
        "etf": nas["ETF"],
        "test_issue": nas["Test Issue"],
    })
    oth = parse(fetch_text(OTHER_LISTED_URL, user_agent))
    oth = pd.DataFrame({
        "ticker": oth["ACT Symbol"],
        "security_name": oth["Security Name"],
        "exchange": oth["Exchange"].map(OTHER_EXCHANGE_CODES).fillna(oth["Exchange"]),
        "etf": oth["ETF"],
        "test_issue": oth["Test Issue"],
    })
    df = pd.concat([nas, oth], ignore_index=True)
    df["ticker_norm"] = df["ticker"].map(norm_ticker)
    return df


def filter_common_stock(df: pd.DataFrame) -> pd.DataFrame:
    df = df[(df["etf"] != "Y") & (df["test_issue"] != "Y")].copy()
    # Preferreds and other special classes carry '$' or similar in the symbol.
    df = df[~df["ticker"].str.contains(r"[\$\^~=+]", regex=True)]
    df = df[~df["security_name"].str.contains(NON_COMMON_PATTERNS)]
    df = df[~df["security_name"].str.contains(PERCENT_IN_NAME)]
    return df


def attach_cik(listed: pd.DataFrame, sec: SecClient) -> pd.DataFrame:
    data = sec.get_json(SEC_TICKERS_URL, "company_tickers_exchange.json")
    tick = pd.DataFrame(data["data"], columns=data["fields"])
    tick["ticker_norm"] = tick["ticker"].map(norm_ticker)
    tick = tick.drop_duplicates("ticker_norm")[["ticker_norm", "cik", "name"]]
    merged = listed.merge(tick, on="ticker_norm", how="left")
    return merged


# --------------------------------------------------------------------------
# Step 2: company profile (US / foreign / SPAC)
# --------------------------------------------------------------------------

def listing_date(forms: list[str], dates: list[str]) -> date | None:
    """Date the company started trading: the earliest final IPO prospectus
    (424B4/424B1) or spin-off Form 10 filed before its first 10-K/10-Q.
    None if it was already reporting before any such event in the window."""
    periodic = [_d(d) for f, d in zip(forms, dates) if f in DOMESTIC_FORMS or f in FOREIGN_FORMS]
    first_periodic = min(periodic) if periodic else None
    events = sorted(_d(d) for f, d in zip(forms, dates) if f in LISTING_EVENT_FORMS)
    for ev in events:
        if first_periodic is None or ev <= first_periodic:
            return ev
    return None


def company_profile(sub: dict, today: date | None = None) -> dict:
    today = today or date.today()
    recent = (sub or {}).get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", []) or [""] * len(forms)
    annual_forms = [f for f in forms if f in DOMESTIC_FORMS or f in FOREIGN_FORMS]
    latest_report_form = annual_forms[0] if annual_forms else None
    # A new US listing that hasn't filed its first 10-Q yet (e.g. a fresh IPO).
    awaiting_first_report = (
        latest_report_form is None
        and any(f in US_REGISTRATION_FORMS or f in ("424B4", "424B1") for f in forms)
        and not any(f in FOREIGN_REGISTRATION_FORMS for f in forms))
    try:
        listed_on = listing_date(forms, dates) if all(dates) else None
    except ValueError:
        listed_on = None
    addr = (sub or {}).get("addresses", {}).get("business", {}) or {}
    state = (addr.get("stateOrCountry") or "").upper()
    sic = str((sub or {}).get("sic") or "")
    return {
        "sec_name": (sub or {}).get("name"),
        "sic": sic,
        "sic_description": (sub or {}).get("sicDescription"),
        "state_of_incorporation": (sub or {}).get("stateOfIncorporation"),
        "business_state": state,
        "latest_report_form": latest_report_form,
        "awaiting_first_report": awaiting_first_report,
        "files_domestic_reports": (latest_report_form in DOMESTIC_FORMS if latest_report_form
                                   else awaiting_first_report),
        "listing_date": listed_on,
        "recent_listing": bool(listed_on and (today - listed_on).days <= RECENT_LISTING_DAYS),
        "us_address": state in US_STATES,
        "is_spac": sic == "6770",
    }


def sic_sector(sic: str) -> str:
    try:
        s = int(sic)
    except (TypeError, ValueError):
        return "Unknown"
    if s < 1000:
        return "Agriculture"
    if s < 1500:
        return "Mining & Energy"
    if s < 1800:
        return "Construction"
    if s < 4000:
        # Split out tech-heavy manufacturing so the table is more useful.
        if 2830 <= s <= 2836:
            return "Pharma & Biotech"
        if 3570 <= s <= 3579 or 3660 <= s <= 3679:
            return "Tech Hardware & Semis"
        if 3840 <= s <= 3851:
            return "Medical Devices"
        return "Manufacturing (other)"
    if s < 5000:
        return "Transport, Utilities & Telecom"
    if s < 5200:
        return "Wholesale Trade"
    if s < 6000:
        return "Retail Trade"
    if s < 6800:
        return "Finance, Insurance & Real Estate"
    if s < 9000:
        if 7370 <= s <= 7379:
            return "Software & IT Services"
        if 8000 <= s <= 8099:
            return "Health Services"
        return "Services (other)"
    return "Other / Nonclassifiable"


# --------------------------------------------------------------------------
# Step 3: TTM figures from XBRL company facts
# --------------------------------------------------------------------------

def _d(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def duration_facts(facts: dict, concept: str) -> list[dict]:
    """USD duration facts for a us-gaap concept, one value per (start, end),
    keeping the most recently filed value (so restatements win)."""
    try:
        units = facts["facts"]["us-gaap"][concept]["units"]["USD"]
    except (KeyError, TypeError):
        return []
    best: dict[tuple, dict] = {}
    for f in units:
        if "start" not in f or "end" not in f or f.get("val") is None:
            continue
        key = (f["start"], f["end"])
        if key not in best or f.get("filed", "") > best[key].get("filed", ""):
            best[key] = f
    out = []
    for f in best.values():
        s, e = _d(f["start"]), _d(f["end"])
        out.append({"start": s, "end": e, "days": (e - s).days + 1, "val": float(f["val"])})
    return out


def _near(a: date, b: date, tol: int) -> bool:
    return abs((a - b).days) <= tol


def ttm_value(facts_list: list[dict]) -> tuple[float | None, date | None, str]:
    """Trailing-twelve-month value ending at the latest available period.

    Returns (value, period_end, method). Methods, in order of preference:
      annual        - latest period is a full fiscal year
      ytd_bridge    - YTD(now) + prior full year - YTD(same period last year)
      four_quarters - sum of four consecutive ~quarterly periods
      annual_stale  - most recent full year, older than the latest quarter
    """
    if not facts_list:
        return None, None, "none"
    annual = [f for f in facts_list if 350 <= f["days"] <= 380]
    latest_end = max(f["end"] for f in facts_list)

    # 1. Full fiscal year ends on the latest date.
    for f in annual:
        if f["end"] == latest_end:
            return f["val"], latest_end, "annual"

    # 2. YTD bridge.
    ytd_now = [f for f in facts_list if f["end"] == latest_end and 80 <= f["days"] < 350]
    ytd_now.sort(key=lambda f: f["days"], reverse=True)
    for cur in ytd_now:
        fy_prior_end = cur["start"] - timedelta(days=1)
        prior_fy = [f for f in annual if _near(f["end"], fy_prior_end, 7)]
        prior_ytd = [f for f in facts_list
                     if _near(f["end"], latest_end - timedelta(days=365), 10)
                     and abs(f["days"] - cur["days"]) <= 10]
        if prior_fy and prior_ytd:
            val = cur["val"] + prior_fy[0]["val"] - prior_ytd[0]["val"]
            return val, latest_end, "ytd_bridge"

    # 3. Four consecutive quarters.
    quarters = sorted([f for f in facts_list if 80 <= f["days"] <= 100],
                      key=lambda f: f["end"], reverse=True)
    if quarters and quarters[0]["end"] == latest_end:
        chain = [quarters[0]]
        for q in quarters[1:]:
            if _near(q["end"], chain[-1]["start"] - timedelta(days=1), 7):
                chain.append(q)
                if len(chain) == 4:
                    return sum(c["val"] for c in chain), latest_end, "four_quarters"

    # 4. Fall back to the latest full year.
    if annual:
        a = max(annual, key=lambda f: f["end"])
        return a["val"], a["end"], "annual_stale"
    return None, None, "none"


def ttm_for_concepts(facts: dict, concepts: list[str]):
    """TTM value from whichever concept has the most recent data.

    Companies sometimes switch tags (e.g. from NetIncomeLoss to ProfitLoss),
    leaving the old tag frozen years ago. So pick the concept whose TTM ends
    latest; on a tie, the earlier concept in the list wins."""
    best = (None, None, "none", None)
    for c in concepts:
        val, end, method = ttm_value(duration_facts(facts, c))
        if val is not None and (best[1] is None or end > best[1]):
            best = (val, end, method, c)
    return best


def shares_outstanding(facts: dict) -> float | None:
    """Cover-page shares outstanding, summed across share classes reported on
    the same filing and date."""
    try:
        units = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    except (KeyError, TypeError):
        return None
    if not units:
        return None
    latest = max(units, key=lambda f: (f.get("filed", ""), f.get("end", "")))
    same = [f["val"] for f in units
            if f.get("accn") == latest.get("accn") and f.get("end") == latest.get("end")]
    return float(sum(same))


# --------------------------------------------------------------------------
# Step 4: prices (optional)
# --------------------------------------------------------------------------

def latest_prices(tickers: list[str]) -> dict[str, float]:
    try:
        import yfinance as yf
    except ImportError:
        print("  yfinance not installed; skipping market cap. (pip install yfinance)")
        return {}
    prices: dict[str, float] = {}
    yahoo = {t: t.replace(".", "-") for t in tickers}
    syms = list(yahoo.values())
    for i in range(0, len(syms), 200):
        batch = syms[i:i + 200]
        try:
            data = yf.download(batch, period="5d", interval="1d", progress=False,
                               auto_adjust=False, group_by="column", threads=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  price batch failed ({exc}); continuing")
            continue
        if data is None or data.empty:
            continue
        close = data["Close"]
        if isinstance(close, pd.Series):
            close = close.to_frame(batch[0])
        last = close.ffill().iloc[-1]
        for sym, px in last.items():
            if pd.notna(px):
                prices[sym] = float(px)
    return {t: prices[y] for t, y in yahoo.items() if y in prices}


def yahoo_shares(tickers: list[str]) -> dict[str, float]:
    """Shares outstanding from Yahoo, for companies whose SEC cover page
    has no share count yet (common for brand-new IPOs)."""
    try:
        import yfinance as yf
    except ImportError:
        return {}
    out: dict[str, float] = {}
    for t in tickers:
        try:
            n = yf.Ticker(t.replace(".", "-")).fast_info["shares"]
        except Exception:  # noqa: BLE001
            continue
        if n and n > 0:
            out[t] = float(n)
    return out


def load_overrides(path: Path) -> pd.DataFrame:
    """Manually entered figures (e.g. from an IPO prospectus) for companies
    that have no XBRL data yet. Used only when XBRL data is missing or stale."""
    if not path.exists():
        return pd.DataFrame(columns=["ticker"])
    ov = pd.read_csv(path, comment="#", dtype={"ticker": str})
    ov["ticker"] = ov["ticker"].str.strip().str.upper()
    return ov.drop_duplicates("ticker", keep="last").set_index("ticker")


def index_members(key: str) -> set[str]:
    """Normalized tickers in an index: from index_members/<key>.csv if present,
    otherwise from the index's Wikipedia constituents table."""
    label, url = INDEXES[key]
    local = INDEX_DIR / f"{key}.csv"
    if local.exists():
        df = pd.read_csv(local, dtype=str)
        col = next(c for c in df.columns if c.strip().lower() in ("ticker", "symbol"))
        return {norm_ticker(t) for t in df[col].dropna()}
    # Generic client name: no need to send the SEC contact email to Wikipedia.
    html = fetch_text(url, "shakeout-breakout-research-script/1.0 (python-requests)")
    best: set[str] = set()
    for table in pd.read_html(io.StringIO(html)):
        cols = {str(c).strip().lower(): c for c in table.columns}
        col = cols.get("symbol") or cols.get("ticker")
        if col is None:
            continue
        tickers = {norm_ticker(t) for t in table[col].dropna().astype(str)
                   if re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{0,7}", t.strip())}
        if len(tickers) > len(best):
            best = tickers
    if len(best) < 90:
        raise RuntimeError(f"Could not find the {label} constituents table at {url}")
    return best


def cap_bucket(mc) -> str:
    if mc is None or pd.isna(mc):
        return "Unknown"
    for label, lo in MARKET_CAP_BUCKETS:
        if mc >= lo:
            return label
    return "Unknown"


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def summarize(df: pd.DataFrame, by: str | None, subsets: dict | None = None) -> pd.DataFrame:
    """% unprofitable overall (by=None), per value of column `by`, or for named
    boolean-column subsets (which may overlap, e.g. index membership)."""
    classified = df[df["status"].isin(["profitable", "unprofitable"])]
    if subsets is not None:
        groups = [(label, classified[mask.loc[classified.index]], df[mask])
                  for label, mask in subsets.items()]
    elif by is None:
        groups = [("All companies", classified, df)]
    else:
        groups = [(k, g, df[df[by] == k]) for k, g in classified.groupby(by)]
    rows = []
    for key, g, full in groups:
        n_unprof = int((g["status"] == "unprofitable").sum())
        row = {
            "breakdown": by or "overall",
            "group": key,
            "companies_with_data": len(g),
            "unprofitable": n_unprof,
            "pct_unprofitable": round(100 * n_unprof / len(g), 1) if len(g) else None,
            "no_data_excluded": int((full["status"] == "no_data").sum()),
        }
        op = g.dropna(subset=["ttm_operating_income"])
        row["pct_operating_loss"] = (round(100 * (op["ttm_operating_income"] < 0).mean(), 1)
                                     if len(op) else None)
        if "market_cap" in g and g["market_cap"].notna().any():
            mc = g.dropna(subset=["market_cap"])
            tot = mc["market_cap"].sum()
            row["pct_of_market_cap_unprofitable"] = (
                round(100 * mc.loc[mc["status"] == "unprofitable", "market_cap"].sum() / tot, 1)
                if tot else None)
        rows.append(row)
    out = pd.DataFrame(rows)
    if by is not None and subsets is None and len(out):
        out = out.sort_values("companies_with_data", ascending=False)
    return out


# --------------------------------------------------------------------------
# README results section
# --------------------------------------------------------------------------

BREAKDOWN_TITLES = [
    ("index", "By index"),
    ("listing_age", "By listing age"),
    ("market_cap_bucket", "By market cap"),
    ("exchange", "By exchange"),
    ("sector", "By sector"),
]


def _fmt(v, pct=False) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "–"
    if pct:
        return f"{float(v):.1f}%"
    return f"{int(v):,}"


def render_results_markdown(summary: pd.DataFrame, run_date: date) -> str:
    """Markdown block for the top of the README: run date, headline, tables."""
    overall = summary[summary["breakdown"] == "overall"].iloc[0]
    lines = [
        "## Latest results",
        "",
        f"**Last run: {run_date:%B} {run_date.day}, {run_date.year}**",
        "",
        f"- **{_fmt(overall['pct_unprofitable'], True)}** of US companies on US exchanges "
        f"are unprofitable (TTM GAAP net income < 0): "
        f"{_fmt(overall['unprofitable'])} of {_fmt(overall['companies_with_data'])} "
        f"companies with usable data.",
        f"- {_fmt(overall['pct_operating_loss'], True)} have an operating loss "
        f"(among companies that report operating income).",
    ]
    if "pct_of_market_cap_unprofitable" in overall and pd.notna(overall.get("pct_of_market_cap_unprofitable")):
        lines.append(f"- Unprofitable companies make up "
                     f"{_fmt(overall['pct_of_market_cap_unprofitable'], True)} of total market cap.")
    lines.append(f"- {_fmt(overall['no_data_excluded'])} companies with missing or stale data "
                 f"are left out of the percentages.")
    header = ("| Group | Companies | Unprofitable | % unprofitable | % operating loss "
              "| % of market cap unprofitable | No data (excluded) |")
    for key, title in BREAKDOWN_TITLES:
        part = summary[summary["breakdown"] == key]
        if part.empty:
            continue
        if key == "market_cap_bucket":
            order = [label for label, _ in MARKET_CAP_BUCKETS] + ["Unknown"]
            part = part.assign(_o=part["group"].map({g: i for i, g in enumerate(order)})) \
                       .sort_values("_o")
        lines += ["", f"### {title}", "", header, "|---|---:|---:|---:|---:|---:|---:|"]
        for _, r in part.iterrows():
            lines.append(
                f"| {r['group']} | {_fmt(r['companies_with_data'])} | {_fmt(r['unprofitable'])} "
                f"| {_fmt(r['pct_unprofitable'], True)} | {_fmt(r['pct_operating_loss'], True)} "
                f"| {_fmt(r.get('pct_of_market_cap_unprofitable'), True)} "
                f"| {_fmt(r['no_data_excluded'])} |")
    if (summary["breakdown"] == "index").any():
        lines += ["", "_Index rows overlap, so they don't add up to the total._"]
    lines += ["", "_Generated by `unprofitable_us_stocks.py`. See the method and caveats below._"]
    return "\n".join(lines)


def update_readme(block: str, path: Path | None = None) -> bool:
    """Replace the text between the RESULTS markers in the README."""
    path = path or README_PATH
    if not path.exists():
        return False
    text = path.read_text()
    if RESULTS_START in text and RESULTS_END in text:
        head, rest = text.split(RESULTS_START, 1)
        _, tail = rest.split(RESULTS_END, 1)
    else:  # no markers yet: put the section right after the title line
        first, _, remainder = text.partition("\n")
        head, tail = first + "\n\n", "\n\n" + remainder.lstrip("\n")
    path.write_text(f"{head}{RESULTS_START}\n{block}\n{RESULTS_END}{tail}")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out", default=str(DEFAULT_OUT_DIR), help="output folder")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE_DIR), help="SEC response cache folder")
    ap.add_argument("--limit", type=int, default=0, help="only process N companies (testing)")
    ap.add_argument("--no-market-cap", action="store_true", help="skip Yahoo price lookup")
    ap.add_argument("--refresh", action="store_true", help="ignore cached SEC data")
    ap.add_argument("--no-index", action="store_true",
                    help="skip the S&P 500 / Nasdaq-100 breakdown")
    ap.add_argument("--no-readme", action="store_true",
                    help="don't rewrite the 'Latest results' section of README.md")
    ap.add_argument("--readme-only", action="store_true",
                    help="rebuild the README results from the existing output/summary.csv and exit")
    args = ap.parse_args()

    if args.readme_only:
        summary_path = Path(args.out) / "summary.csv"
        run_date = datetime.fromtimestamp(summary_path.stat().st_mtime).date()
        update_readme(render_results_markdown(pd.read_csv(summary_path), run_date))
        print(f"Updated {README_PATH} from {summary_path} (run date {run_date})")
        return 0

    if not SEC_USER_AGENT or "@" not in SEC_USER_AGENT:
        print('Set EDGAR_USER_AGENT first, e.g.  export EDGAR_USER_AGENT="shakeout-breakout you@example.com"\n'
              "(The SEC blocks requests that don't identify a name and email.)")
        return 1

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    sec = SecClient(SEC_USER_AGENT, Path(args.cache), refresh=args.refresh)
    today = date.today()

    print("1/5  Loading exchange-listed securities from Nasdaq Trader ...")
    listed = load_listed_securities(SEC_USER_AGENT)
    print(f"     {len(listed):,} listed securities")
    common = filter_common_stock(listed)
    print(f"     {len(common):,} after removing ETFs, test issues, preferreds, warrants, units, rights, notes, ADRs")

    print("2/5  Matching tickers to SEC company IDs ...")
    common = attach_cik(common, sec)
    unmatched = common["cik"].isna().sum()
    common = common.dropna(subset=["cik"])
    common["cik"] = common["cik"].astype(int)
    # One row per company; keep the first-listed ticker as its primary.
    companies = (common.groupby("cik", as_index=False)
                 .agg(ticker=("ticker", "first"),
                      all_tickers=("ticker", lambda s: " ".join(sorted(set(s)))),
                      exchange=("exchange", "first"),
                      security_name=("security_name", "first")))
    print(f"     {len(companies):,} companies ({unmatched:,} securities had no SEC match and were dropped)")
    if args.limit:
        companies = companies.sample(n=min(args.limit, len(companies)), random_state=1)
        print(f"     --limit: using a random sample of {len(companies)}")

    print("3/5  Reading SEC company profiles (US vs foreign, SPACs) ...")
    profiles = []
    for i, cik in enumerate(companies["cik"], 1):
        sub = sec.get_json(SEC_SUBMISSIONS_URL.format(cik=cik), f"sub_{cik}.json",
                           trim=trim_submissions, version=SUBMISSIONS_TRIM_VERSION)
        profiles.append({"cik": cik, **company_profile(sub, today)})
        if i % 250 == 0:
            print(f"     {i:,}/{len(companies):,}")
    companies = companies.merge(pd.DataFrame(profiles), on="cik", how="left")

    excluded = pd.Series("", index=companies.index)
    excluded[~companies["files_domestic_reports"].astype(bool)] = \
        "foreign filer (20-F/40-F/F-1) or no SEC reports"
    excluded[(excluded == "") & ~companies["us_address"]] = "business address outside US"
    excluded[(excluded == "") & companies["is_spac"]] = "SPAC / blank check"
    companies["excluded_reason"] = excluded
    print("     Excluded:")
    for reason, n in companies.loc[excluded != "", "excluded_reason"].value_counts().items():
        print(f"       {n:>5,}  {reason}")
    universe = companies[excluded == ""].copy()
    print(f"     {len(universe):,} US operating companies in the universe "
          f"({int(universe['awaiting_first_report'].sum())} new listings with no 10-Q yet, "
          f"{int(universe['recent_listing'].sum())} listed in the last {RECENT_LISTING_DAYS} days)")

    print("4/5  Computing trailing-twelve-month net and operating income from XBRL ...")
    rows = []
    for i, cik in enumerate(universe["cik"], 1):
        facts = sec.get_json(SEC_FACTS_URL.format(cik=cik), f"facts_{cik}.json",
                             trim=trim_facts, version=FACTS_TRIM_VERSION)
        ni, ni_end, ni_method, ni_concept = ttm_for_concepts(facts or {}, NET_INCOME_CONCEPTS)
        oi, _, _, _ = ttm_for_concepts(facts or {}, OPERATING_INCOME_CONCEPTS)
        stale = ni_end is not None and (today - ni_end).days > STALE_AFTER_DAYS
        if ni is None:
            status, note = "no_data", "no XBRL net income"
            if universe.loc[universe["cik"] == cik, "awaiting_first_report"].any():
                note = "new listing, no 10-Q filed yet"
        elif stale:
            status, note = "no_data", f"latest data ends {ni_end} (stale)"
        else:
            status, note = ("unprofitable" if ni < 0 else "profitable"), ""
        rows.append({
            "cik": cik,
            "ttm_net_income": ni,
            "ttm_operating_income": oi,
            "period_end": ni_end,
            "ttm_method": ni_method,
            "net_income_concept": ni_concept,
            "shares_outstanding": shares_outstanding(facts or {}),
            "status": status,
            "status_note": note,
            "data_source": "SEC XBRL" if status != "no_data" else "",
        })
        if i % 250 == 0:
            print(f"     {i:,}/{len(universe):,}")
    universe = universe.merge(pd.DataFrame(rows), on="cik", how="left")
    universe["sector"] = universe["sic"].map(sic_sector)

    # Manual overrides (ipo_overrides.csv) fill in companies with no usable XBRL data.
    overrides = load_overrides(OVERRIDES_FILE)
    applied = []
    for idx, row in universe[universe["status"] == "no_data"].iterrows():
        if row["ticker"] not in overrides.index:
            continue
        ov = overrides.loc[row["ticker"]]
        ni = float(ov["ttm_net_income"])
        universe.loc[idx, ["ttm_net_income", "period_end", "ttm_method", "status", "status_note",
                           "data_source"]] = [
            ni, ov.get("period_end"), "override",
            "unprofitable" if ni < 0 else "profitable",
            "from ipo_overrides.csv", str(ov.get("source", "manual override"))]
        if pd.notna(ov.get("ttm_operating_income")):
            universe.loc[idx, "ttm_operating_income"] = float(ov["ttm_operating_income"])
        applied.append(row["ticker"])
    if applied:
        print(f"     Applied manual overrides for: {', '.join(applied)}")

    # Flag values too large to be real (usually a units error in the filing).
    universe["data_flag"] = ""
    big = universe["ttm_net_income"].abs() > IMPLAUSIBLE_ABS_INCOME
    universe.loc[big, "data_flag"] = "implausible net income (check filing units)"
    if big.any():
        print(f"     Flagged implausible net income: {', '.join(universe.loc[big, 'ticker'])}")
    # Index membership (a company counts if any of its share classes is in the index).
    index_cols = []
    if not args.no_index:
        print("     Matching companies to the S&P 500 and Nasdaq-100 ...")
        ticker_sets = universe["all_tickers"].fillna("").map(lambda s: {norm_ticker(t) for t in s.split()})
        for key, (label, _) in INDEXES.items():
            col = f"in_{key}"
            try:
                members = index_members(key)
            except Exception as exc:  # noqa: BLE001
                print(f"     warning: could not load {label} members ({exc}); skipping it")
                continue
            universe[col] = ticker_sets.map(lambda ts: bool(ts & members))
            all_listed = companies["all_tickers"].fillna("").map(
                lambda s: bool({norm_ticker(t) for t in s.split()} & members))
            dropped = companies.loc[all_listed & (companies["excluded_reason"] != ""), "ticker"]
            print(f"     {label}: {len(members)} index tickers -> {int(universe[col].sum())} companies "
                  f"in the universe; {len(dropped)} excluded as foreign/SPAC"
                  + (f" ({', '.join(sorted(dropped)[:15])}{'...' if len(dropped) > 15 else ''})"
                     if len(dropped) else ""))
            index_cols.append((col, label))
    universe["listing_age"] = universe["recent_listing"].map(
        {True: f"Listed in last {RECENT_LISTING_DAYS} days", False: "Listed earlier"})

    if args.no_market_cap:
        universe["price"] = None
        universe["shares_source"] = ""
        universe["market_cap"] = None
    else:
        print("5/5  Fetching latest prices from Yahoo Finance for market cap ...")
        prices = latest_prices(universe["ticker"].tolist())
        universe["price"] = universe["ticker"].map(prices)
        universe["shares_source"] = universe["shares_outstanding"].notna().map(
            {True: "SEC cover page", False: ""})
        missing = universe.loc[universe["shares_outstanding"].isna() & universe["price"].notna(), "ticker"]
        if len(missing):
            print(f"     Looking up Yahoo share counts for {len(missing)} companies missing one at the SEC ...")
            ysh = yahoo_shares(missing.tolist())
            fill = universe["ticker"].map(ysh)
            got = universe["shares_outstanding"].isna() & fill.notna()
            universe.loc[got, "shares_outstanding"] = fill[got]
            universe.loc[got, "shares_source"] = "Yahoo"
        universe["market_cap"] = universe["price"] * universe["shares_outstanding"]
    universe["market_cap_bucket"] = universe["market_cap"].map(cap_bucket)

    # ---- Outputs ----
    cols = ["ticker", "all_tickers", "sec_name", "exchange", "sector", "sic", "sic_description",
            "business_state", *[c for c, _ in index_cols], "listing_date", "listing_age",
            "status", "status_note",
            "data_source", "data_flag", "ttm_net_income", "ttm_operating_income",
            "period_end", "ttm_method", "net_income_concept", "shares_outstanding", "shares_source",
            "price", "market_cap", "market_cap_bucket", "cik"]
    universe[cols].sort_values(["status", "ticker"]).to_csv(out_dir / "companies.csv", index=False)
    companies.loc[excluded != "", ["ticker", "sec_name", "exchange", "excluded_reason", "cik"]] \
        .to_csv(out_dir / "excluded_companies.csv", index=False)

    parts = [summarize(universe, None), summarize(universe, "exchange"),
             summarize(universe, "sector"), summarize(universe, "listing_age")]
    if index_cols:
        subsets = {label: universe[col] for col, label in index_cols}
        in_any = pd.concat([universe[c] for c, _ in index_cols], axis=1).any(axis=1)
        subsets["Not in " + " or ".join(l for _, l in index_cols)] = ~in_any
        idx_summary = summarize(universe, "index", subsets=subsets)
        idx_summary["breakdown"] = "index"
        parts.insert(1, idx_summary)
    if universe["market_cap"].notna().any():
        parts.append(summarize(universe, "market_cap_bucket"))
    summary = pd.concat(parts, ignore_index=True)
    summary.to_csv(out_dir / "summary.csv", index=False)

    overall = parts[0].iloc[0]
    print("\n" + "=" * 70)
    print(f"US companies on US exchanges with usable data: {overall['companies_with_data']:,}")
    print(f"Unprofitable (TTM GAAP net income < 0):        {overall['unprofitable']:,}  "
          f"= {overall['pct_unprofitable']}%")
    print(f"With an operating loss:                        {overall['pct_operating_loss']}%")
    if "pct_of_market_cap_unprofitable" in overall and pd.notna(overall.get("pct_of_market_cap_unprofitable")):
        print(f"Share of total market cap that is unprofitable: {overall['pct_of_market_cap_unprofitable']}%")
    print(f"Excluded for missing/stale data:               {overall['no_data_excluded']:,}")
    print("=" * 70)
    with pd.option_context("display.max_rows", 200, "display.width", 160):
        print(summary.to_string(index=False))
    print(f"\nWrote {out_dir/'companies.csv'}, {out_dir/'summary.csv'}, {out_dir/'excluded_companies.csv'}")
    if args.limit or args.no_readme:
        print("README not updated (test run or --no-readme).")
    elif update_readme(render_results_markdown(summary, today)):
        print(f"Updated the 'Latest results' section of {README_PATH} (remember to commit it).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
