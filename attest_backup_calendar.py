"""Record the coverage fingerprint after reviewing a complete exchange year."""
import argparse
import csv
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("calendar", choices=("nse", "mcx"))
parser.add_argument("year", type=int)
args = parser.parse_args()
root = Path(__file__).resolve().parent
with (root / f"{args.calendar}_holidays.csv").open(encoding="utf-8-sig", newline="") as source:
    if args.calendar == "nse":
        rows = {datetime.strptime(line.strip(), "%d-%b-%Y").date(): (0, 0)
                for line in source if line.strip()}
    else:
        rows = {}
        for row in csv.DictReader(source):
            day = date.fromisoformat(row["date"])
            statuses = (row["morning_session"], row["evening_session"])
            if any(status not in ("Open", "Closed") for status in statuses):
                parser.error(f"Invalid MCX sessions for {day}")
            value = tuple(int(status == "Open") for status in statuses)
            if day in rows and rows[day] != value:
                parser.error(f"Conflicting sessions for {day}")
            rows[day] = value

entries = "".join(f"{day.isoformat()},{morning},{evening}\n"
                  for day, (morning, evening) in sorted(rows.items()) if day.year == args.year)
if not entries:
    parser.error("No entries for the requested year")
manifest = root / "backup_calendar_coverage.json"
coverage = json.loads(manifest.read_text()) if manifest.exists() else {}
coverage.setdefault(args.calendar, {})[str(args.year)] = sha256(entries.encode()).hexdigest()
manifest.write_text(json.dumps(coverage, indent=2, sort_keys=True) + "\n")
