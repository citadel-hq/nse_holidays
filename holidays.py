import csv
import json
import logging
import os
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Set

import pandas as pd
from bs4 import BeautifulSoup
from nsepython import nse_holidays

from refresh_utils import atomic_write_text, retry_call

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
NSE_CSV_PATH = os.path.join(SCRIPT_DIR, "nse_holidays.csv")
MCX_CSV_PATH = os.path.join(SCRIPT_DIR, "mcx_holidays.csv")

UPSTOX_HOLIDAYS_URL = "https://api.upstox.com/v2/market/holidays"
GROWW_MCX_HOLIDAYS_URL = "https://groww.in/p/mcx-holidays"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html, */*",
}
IST = timezone(timedelta(hours=5, minutes=30))


def _fetch_url_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers=HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _parse_date(date_str: str) -> Optional[datetime]:
    """Parse date strings across DD-Mon-YYYY, DD-Month-YYYY, and YYYY-MM-DD formats."""
    cleaned = date_str.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def _normalize_session_status(raw_status: str) -> str:
    """Normalize Groww session cell values to 'Open' or 'Closed'."""
    text = raw_status.strip().lower()
    if "open" in text and "closed" not in text:
        return "Open"
    return "Closed"


def _format_holiday_name(name: str) -> str:
    """Clean holiday descriptions and tag Diwali Laxmi Pujan with Muhurat Trading."""
    cleaned = name.strip().rstrip("*").strip()
    if "diwali" in cleaned.lower() and "laxmi" in cleaned.lower() and "muhurat" not in cleaned.lower():
        return f"{cleaned} (Muhurat Trading)"
    return cleaned


def _fetch_upstox_mcx_holidays() -> List[Dict[str, str]]:
    """Fetch MCX trading holidays and session timings from the public Upstox API."""
    def _load() -> Dict:
        return json.loads(_fetch_url_text(UPSTOX_HOLIDAYS_URL, timeout=15))

    payload = retry_call("Upstox MCX holidays", _load)

    records: List[Dict[str, str]] = []
    for entry in payload.get("data", []):
        holiday_type = entry.get("holiday_type", "")
        description = entry.get("description", "").strip()
        date_str = entry.get("date", "").strip()
        if not date_str:
            continue

        closed_exchanges = set(entry.get("closed_exchanges", []))
        open_mcx = [x for x in entry.get("open_exchanges", []) if x.get("exchange") == "MCX"]

        if holiday_type in ("TRADING_HOLIDAY", "SPECIAL_TIMING"):
            if "MCX" in closed_exchanges:
                morning, evening = "Closed", "Closed"
            elif open_mcx:
                start_ist = datetime.fromtimestamp(open_mcx[0]["start_time"] / 1000, IST)
                end_ist = datetime.fromtimestamp(open_mcx[0]["end_time"] / 1000, IST)
                duration_hours = (end_ist - start_ist).total_seconds() / 3600.0
                if "laxmi" in description.lower() or "muhurat" in description.lower() or duration_hours <= 3.0:
                    # Regular sessions remain closed on Muhurat / brief special windows.
                    morning, evening = "Closed", "Closed"
                elif start_ist.hour >= 17:
                    morning, evening = "Closed", "Open"
                elif end_ist.hour < 17 or (end_ist.hour == 17 and end_ist.minute == 0):
                    morning, evening = "Open", "Closed"
                elif start_ist.hour <= 9 and end_ist.hour >= 23:
                    continue
                else:
                    morning, evening = "Closed", "Closed"
            else:
                continue
        else:
            continue

        records.append({
            "date": date_str,
            "holiday": _format_holiday_name(description),
            "morning_session": morning,
            "evening_session": evening,
        })
    return records


def _fetch_groww_mcx_holidays() -> List[Dict[str, str]]:
    """Fetch MCX weekday (including Jan 1 evening closure) and weekend holidays from Groww."""
    html = retry_call("Groww MCX holidays", lambda: _fetch_url_text(GROWW_MCX_HOLIDAYS_URL, timeout=15))

    soup = BeautifulSoup(html, "html.parser")
    records: List[Dict[str, str]] = []

    for table in soup.find_all("table"):
        rows = [
            [cell.get_text(" ", strip=True) for cell in tr.find_all(["th", "td"])]
            for tr in table.find_all("tr")
        ]
        if not rows:
            continue

        headers = [h.lower() for h in rows[0]]
        if len(headers) >= 5 and "morning" in headers[3] and "evening" in headers[4]:
            for row in rows[1:]:
                if len(row) < 5:
                    continue
                parsed = _parse_date(row[0])
                if not parsed:
                    continue
                records.append({
                    "date": parsed.strftime("%Y-%m-%d"),
                    "holiday": _format_holiday_name(row[2]),
                    "morning_session": _normalize_session_status(row[3]),
                    "evening_session": _normalize_session_status(row[4]),
                })
        elif len(headers) == 3 and "holiday" in headers[0] and "date" in headers[1]:
            for row in rows[1:]:
                if len(row) < 3:
                    continue
                parsed = _parse_date(row[1])
                if not parsed:
                    continue
                records.append({
                    "date": parsed.strftime("%Y-%m-%d"),
                    "holiday": _format_holiday_name(row[0]),
                    "morning_session": "Closed",
                    "evening_session": "Closed",
                })

    return records


def _load_existing_nse_holidays(csv_path: str = NSE_CSV_PATH) -> Set[date]:
    """Load existing NSE holiday dates from disk (supporting DD-Mon-YYYY and YYYY-MM-DD)."""
    dates: Set[date] = set()
    if not os.path.exists(csv_path):
        return dates
    with open(csv_path, "r", encoding="utf-8") as f:
        for line in f:
            text = line.strip()
            if not text or text.startswith("#") or text.lower() == "date":
                continue
            parsed = _parse_date(text)
            if parsed is not None:
                dates.add(parsed.date())
    return dates


MIN_HOLIDAYS_PER_YEAR = 8
MAX_HOLIDAY_LOSS_PER_YEAR = 3


def merge_holidays_by_year(existing: Set[date], fetched: Set[date]) -> tuple[Set[date], List[str]]:
    """Replace each calendar year present in fetched; keep years absent from fetched.

    Guard against truncated fetches: if a fetched year has < 8 dates or loses > 3 dates
    compared to existing, keep the old list and return alert messages.
    """
    existing_by_year: Dict[int, Set[date]] = {}
    for d in existing:
        existing_by_year.setdefault(d.year, set()).add(d)

    fetched_by_year: Dict[int, Set[date]] = {}
    for d in fetched:
        fetched_by_year.setdefault(d.year, set()).add(d)

    alerts: List[str] = []
    merged_by_year = {yr: set(ds) for yr, ds in existing_by_year.items()}
    for yr, new_ds in sorted(fetched_by_year.items()):
        old_ds = existing_by_year.get(yr, set())
        if len(new_ds) < MIN_HOLIDAYS_PER_YEAR or (old_ds and len(old_ds) - len(new_ds) > MAX_HOLIDAY_LOSS_PER_YEAR):
            alerts.append(
                f"Truncated NSE holiday fetch for {yr}: got {len(new_ds)} date(s), "
                f"had {len(old_ds)}; keeping existing holiday list."
            )
            continue
        merged_by_year[yr] = set(new_ds)

    if alerts:
        return set(existing), alerts
    merged: Set[date] = set()
    for ds in merged_by_year.values():
        merged.update(ds)
    return merged, alerts


def fetch_and_save_holidays(csv_path: str = NSE_CSV_PATH) -> List[Dict]:
    """Fetch NSE F&O trading holidays, replace fetched years while keeping history, and save.

    Raises RuntimeError on fetch, parse, or truncation failure so callers exit non-zero.
    """
    logging.info("Fetching holidays from NSE")

    def _fetch_fo() -> List[Dict]:
        resp = nse_holidays()
        items = resp.get("FO", []) if isinstance(resp, dict) else []
        if not items:
            raise RuntimeError("No 'FO' holidays returned from NSE")
        return items

    try:
        holidays = retry_call("NSE holidays", _fetch_fo)
    except Exception as e:
        logging.error("Failed to fetch NSE holidays: %s", e)
        raise RuntimeError(f"NSE holiday fetch failed: {e}") from e

    fetched_dates: Set[date] = set()
    for item in holidays:
        raw = str(item.get("tradingDate", "")).strip()
        parsed = _parse_date(raw)
        if parsed is not None:
            fetched_dates.add(parsed.date())

    if not fetched_dates:
        raise RuntimeError("Parsed zero valid dates from NSE 'FO' holiday payload")

    existing_dates = _load_existing_nse_holidays(csv_path)
    merged_dates_set, alerts = merge_holidays_by_year(existing_dates, fetched_dates)
    if alerts:
        for msg in alerts:
            logging.error(msg)
        raise RuntimeError("; ".join(alerts))

    merged_dates = sorted(merged_dates_set)
    atomic_write_text(csv_path, "".join(d.strftime("%d-%b-%Y") + "\n" for d in merged_dates))

    logging.info(
        "Holidays saved to %s (%d total: %d existing, %d fetched)",
        csv_path, len(merged_dates), len(existing_dates), len(fetched_dates),
    )
    return holidays


def fetch_and_save_mcx_holidays(
    nse_fo_holidays: Optional[List[Dict]] = None,
    csv_path: str = MCX_CSV_PATH,
) -> List[str]:
    """Fetch MCX trading holidays (weekday split sessions + weekend holidays) and save mcx_holidays.csv.

    Raises RuntimeError if no source yields usable records (leaving csv_path untouched).
    Returns warning messages for any partial source failure.
    """
    upstox_records: List[Dict[str, str]] = []
    groww_records: List[Dict[str, str]] = []
    warnings: List[str] = []

    try:
        logging.info("Fetching MCX holidays from Upstox API")
        upstox_records = _fetch_upstox_mcx_holidays()
    except Exception as e:
        msg = f"Failed to fetch MCX holidays from Upstox: {e}"
        logging.warning(msg)
        warnings.append(msg)

    try:
        logging.info("Fetching MCX holidays from Groww")
        groww_records = _fetch_groww_mcx_holidays()
    except Exception as e:
        msg = f"Failed to fetch MCX holidays from Groww: {e}"
        logging.warning(msg)
        warnings.append(msg)

    nse_weekend_records: List[Dict[str, str]] = []
    for item in nse_fo_holidays or []:
        if item.get("weekDay") in ("Saturday", "Sunday"):
            parsed = _parse_date(item.get("tradingDate", ""))
            if parsed:
                nse_weekend_records.append({
                    "date": parsed.strftime("%Y-%m-%d"),
                    "holiday": _format_holiday_name(item.get("description", "")),
                    "morning_session": "Closed",
                    "evening_session": "Closed",
                })

    # Only pick a target year backed by primary MCX sources so NSE weekend dates
    # cannot jump ahead of Upstox/Groww and wipe weekday MCX holidays at year-end.
    candidate_years = {
        int(r["date"][:4])
        for r in (upstox_records + groww_records)
        if len(r.get("date", "")) >= 4
    }

    if not candidate_years:
        msg = f"No MCX holiday records retrieved from any source; leaving {csv_path} untouched"
        if warnings:
            msg = f"{msg} ({'; '.join(warnings)})"
        logging.error(msg)
        raise RuntimeError(msg)

    target_year = max(candidate_years)
    year_prefix = f"{target_year}-"

    merged: Dict[str, Dict[str, str]] = {}
    for rec in upstox_records:
        if rec["date"].startswith(year_prefix):
            merged[rec["date"]] = rec

    for rec in groww_records:
        if rec["date"].startswith(year_prefix) and rec["date"] not in merged:
            merged[rec["date"]] = rec

    for rec in nse_weekend_records:
        if rec["date"].startswith(year_prefix) and rec["date"] not in merged:
            merged[rec["date"]] = rec

    # Upstox omits Jan 1 (NSE/BSE are open), so preserve MCX's weekday evening closure
    # if Groww hasn't published the new year's table yet.
    new_years_day = datetime(target_year, 1, 1)
    new_years_key = new_years_day.strftime("%Y-%m-%d")
    if new_years_day.weekday() < 5 and new_years_key not in merged:
        merged[new_years_key] = {
            "date": new_years_key,
            "holiday": "New Year's Day",
            "morning_session": "Open",
            "evening_session": "Closed",
        }

    if not merged:
        msg = f"Merged MCX holiday list for {target_year} is empty; leaving {csv_path} untouched"
        logging.error(msg)
        raise RuntimeError(msg)

    # The API may return just the current year or omit a holiday. Preserve
    # existing rows unless a source supplies an updated session for that date.
    if os.path.exists(csv_path):
        with open(csv_path, encoding="utf-8-sig", newline="") as source:
            existing = {row["date"]: row for row in csv.DictReader(source)}
        # The synthetic/new-year and NSE-weekend fallbacks only fill gaps.
        primary_dates = {row["date"] for row in upstox_records + groww_records}
        merged = {**existing, **{
            day: row for day, row in merged.items()
            if day in primary_dates or day not in existing
        }}

    mcx_df = pd.DataFrame(sorted(merged.values(), key=lambda r: r["date"]))
    mcx_df = mcx_df[["date", "holiday", "morning_session", "evening_session"]]
    atomic_write_text(csv_path, mcx_df.to_csv(index=False))
    logging.info("MCX holidays saved to %s (%d entries)", csv_path, len(mcx_df))
    return warnings


def main(nse_csv_path: str = NSE_CSV_PATH, mcx_csv_path: str = MCX_CSV_PATH) -> int:
    """Refresh NSE and MCX independently; return 1 if either calendar fails."""
    failed: List[str] = []
    fo_holidays: Optional[List[Dict]] = None

    try:
        fo_holidays = fetch_and_save_holidays(csv_path=nse_csv_path)
    except Exception as exc:
        logging.error("NSE holiday sync failed (continuing to MCX): %s", exc)
        failed.append("nse_holidays.csv")

    try:
        mcx_warnings = fetch_and_save_mcx_holidays(fo_holidays, csv_path=mcx_csv_path)
        for warning in mcx_warnings:
            logging.warning("MCX holiday sync degraded: %s", warning)
    except Exception as exc:
        logging.error("MCX holiday sync failed: %s", exc)
        failed.append("mcx_holidays.csv")

    if failed:
        logging.error("Holiday sync completed with failures: %s", ", ".join(failed))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
