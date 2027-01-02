import csv
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import events
import holidays
import refresh_utils


def _http_error(code: int, url: str = "https://example.com") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs=None, fp=io.BytesIO(b""))


def _sample_nse_fo(year: int = 2027, count: int = 10):
    base = date(year, 1, 1)
    return [
        {
            "tradingDate": (base + timedelta(days=i * 20)).strftime("%d-%b-%Y"),
            "weekDay": (base + timedelta(days=i * 20)).strftime("%A"),
            "description": f"Holiday {i + 1}",
        }
        for i in range(count)
    ]


def _sample_mcx_records(year: int = 2027):
    return [
        {"date": f"{year}-01-26", "holiday": "Republic Day", "morning_session": "Closed", "evening_session": "Closed"},
        {"date": f"{year}-03-22", "holiday": "Holi", "morning_session": "Closed", "evening_session": "Open"},
    ]


def _sample_fomc_2026():
    dates = [
        "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
        "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    ]
    return [
        {"date": d, "event": "US Fed FOMC Rate Decision", "category": "CENTRAL_BANK", "country": "US", "impact": "HIGH"}
        for d in dates
    ]


def _write_valid_macro_csv(path: str):
    fieldnames = ["date", "event", "category", "country", "impact", "release_ts_ist", "family"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for ev in _sample_fomc_2026():
            writer.writerow({**ev, "release_ts_ist": "", "family": "US_FOMC"})


class RetryAndAtomicTests(unittest.TestCase):
    def test_retries_transient_error_once_with_bounded_delay(self):
        sleeps = []
        attempts = {"n": 0}

        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise _http_error(503)
            return "ok"

        self.assertEqual(refresh_utils.retry_call("flaky", flaky, sleep_fn=sleeps.append), "ok")
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(sleeps, [15.0])

    def test_fails_fast_on_403_429_and_404(self):
        for code in (403, 404, 429):
            calls = {"n": 0}
            sleeps = []

            def fail(status=code):
                calls["n"] += 1
                raise _http_error(status)

            with self.assertRaises(urllib.error.HTTPError):
                refresh_utils.retry_call("blocked", fail, sleep_fn=sleeps.append)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(sleeps, [])

        for msg in ("nsefetch: HTTP 403 for url", "nsefetch: HTTP 429 for url"):
            calls = {"n": 0}
            sleeps = []

            def fail_msg(text=msg):
                calls["n"] += 1
                raise RuntimeError(text)

            with self.assertRaises(RuntimeError):
                refresh_utils.retry_call("blocked_msg", fail_msg, sleep_fn=sleeps.append)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(sleeps, [])

    def test_staged_output_cleans_up_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "out.csv")
            with open(target, "w", encoding="utf-8") as f:
                f.write("original\n")

            with self.assertRaises(RuntimeError):
                with refresh_utils.staged_output(target) as tmp_path:
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        f.write("corrupt\n")
                    raise RuntimeError("boom")

            with open(target, encoding="utf-8") as f:
                self.assertEqual(f.read(), "original\n")
            self.assertEqual([n for n in os.listdir(tmp) if n.endswith(".tmp")], [])


class HolidaysBehaviorTests(unittest.TestCase):
    def test_nse_403_preserves_nse_and_still_refreshes_mcx(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse_csv = os.path.join(tmp, "nse_holidays.csv")
            mcx_csv = os.path.join(tmp, "mcx_holidays.csv")
            with open(nse_csv, "w", encoding="utf-8") as f:
                f.write("26-Jan-2026\n")

            calls = {"n": 0}

            def blocked():
                calls["n"] += 1
                raise RuntimeError("nsefetch: HTTP 403 for https://www.nseindia.in/api/holiday-master")

            with mock.patch.object(holidays, "nse_holidays", side_effect=blocked), \
                 mock.patch.object(holidays, "_fetch_upstox_mcx_holidays", return_value=_sample_mcx_records(2027)), \
                 mock.patch.object(holidays, "_fetch_groww_mcx_holidays", return_value=[]), \
                 mock.patch.object(refresh_utils.time, "sleep") as sleep_mock:
                rc = holidays.main(nse_csv, mcx_csv)

            self.assertEqual(rc, 1)
            self.assertEqual(calls["n"], 1)
            sleep_mock.assert_not_called()
            with open(nse_csv, encoding="utf-8") as f:
                self.assertEqual(f.read(), "26-Jan-2026\n")
            self.assertTrue(os.path.exists(mcx_csv))

    def test_nse_empty_retries_once_and_truncation_preserves_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse_csv = os.path.join(tmp, "nse_holidays.csv")
            calls = {"n": 0}

            def flaky_nse():
                calls["n"] += 1
                return {} if calls["n"] == 1 else {"FO": _sample_nse_fo(2027, 10)}

            with mock.patch.object(holidays, "nse_holidays", side_effect=flaky_nse), \
                 mock.patch.object(refresh_utils.time, "sleep") as sleep_mock:
                holidays.fetch_and_save_holidays(csv_path=nse_csv)

            self.assertEqual(calls["n"], 2)
            sleep_mock.assert_called_once_with(15.0)
            with open(nse_csv, encoding="utf-8") as f:
                saved = f.read()

            with mock.patch.object(holidays, "nse_holidays", return_value={"FO": _sample_nse_fo(2027, 3)}):
                with self.assertRaises(RuntimeError):
                    holidays.fetch_and_save_holidays(csv_path=nse_csv)
            with open(nse_csv, encoding="utf-8") as f:
                self.assertEqual(f.read(), saved)

    def test_mcx_both_sources_fail_preserves_file_and_keeps_nse(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse_csv = os.path.join(tmp, "nse_holidays.csv")
            mcx_csv = os.path.join(tmp, "mcx_holidays.csv")
            original = "date,holiday,morning_session,evening_session\n2026-01-26,Republic Day,Closed,Closed\n"
            with open(mcx_csv, "w", encoding="utf-8") as f:
                f.write(original)

            with mock.patch.object(holidays, "nse_holidays", return_value={"FO": _sample_nse_fo(2027, 10)}), \
                 mock.patch.object(holidays, "_fetch_upstox_mcx_holidays", side_effect=RuntimeError("down")), \
                 mock.patch.object(holidays, "_fetch_groww_mcx_holidays", side_effect=RuntimeError("down")):
                rc = holidays.main(nse_csv, mcx_csv)

            self.assertEqual(rc, 1)
            self.assertTrue(os.path.exists(nse_csv))
            with open(mcx_csv, encoding="utf-8") as f:
                self.assertEqual(f.read(), original)

    def test_mcx_single_source_failure_still_refreshes_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            mcx_csv = os.path.join(tmp, "mcx_holidays.csv")
            with mock.patch.object(holidays, "_fetch_upstox_mcx_holidays", side_effect=RuntimeError("upstox 503")), \
                 mock.patch.object(holidays, "_fetch_groww_mcx_holidays", return_value=_sample_mcx_records(2027)):
                warnings = holidays.fetch_and_save_mcx_holidays(csv_path=mcx_csv)

            self.assertTrue(os.path.exists(mcx_csv))
            self.assertEqual(len(warnings), 1)
            self.assertIn("Upstox", warnings[0])


class EventsBehaviorTests(unittest.TestCase):
    def test_audit_failure_preserves_existing_csv_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "nse_macro_events.csv")
            _write_valid_macro_csv(csv_path)
            with open(csv_path, "rb") as f:
                original_bytes = f.read()

            with mock.patch.object(events, "fetch_fomc_official_events", return_value=_sample_fomc_2026()[:-1]), \
                 mock.patch.object(events, "fetch_api_events", return_value=[]), \
                 mock.patch.object(events, "audit_macro_events", return_value=False):
                with self.assertRaises(RuntimeError):
                    events.update_macro_events(csv_path=csv_path)

            with open(csv_path, "rb") as f:
                self.assertEqual(f.read(), original_bytes)
            self.assertEqual([n for n in os.listdir(tmp) if n.endswith(".tmp")], [])

    def test_all_live_sources_fail_preserves_existing_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "nse_macro_events.csv")
            _write_valid_macro_csv(csv_path)
            with open(csv_path, "rb") as f:
                original_bytes = f.read()

            with mock.patch.object(events, "fetch_fomc_official_events", side_effect=_http_error(503)), \
                 mock.patch.object(events, "fetch_api_events", side_effect=_http_error(500)):
                with self.assertRaises(RuntimeError):
                    events.update_macro_events(csv_path=csv_path)

            with open(csv_path, "rb") as f:
                self.assertEqual(f.read(), original_bytes)

    def test_single_source_failure_still_promotes_audited_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "nse_macro_events.csv")
            _write_valid_macro_csv(csv_path)

            with mock.patch.object(events, "fetch_fomc_official_events", return_value=_sample_fomc_2026()), \
                 mock.patch.object(events, "fetch_api_events", side_effect=_http_error(503)):
                fomc_dates = events.update_macro_events(csv_path=csv_path)

            self.assertEqual(len(fomc_dates), 8)


class WorkflowSanityTests(unittest.TestCase):
    def test_workflow_is_minimal_explicit_and_skips_pr_fetches(self):
        wf_path = os.path.join(REPO_ROOT, ".github", "workflows", "main.yml")
        with open(wf_path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("git add -- nse_holidays.csv mcx_holidays.csv nse_macro_events.csv", content)
        self.assertNotIn("git add --all", content)
        self.assertNotIn("status.json", content)
        self.assertIn("continue-on-error: true", content)
        self.assertIn("steps.holidays.outcome != 'success' || steps.events.outcome != 'success'", content)
        self.assertGreaterEqual(content.count("if: github.event_name != 'pull_request'"), 3)


if __name__ == "__main__":
    unittest.main()
