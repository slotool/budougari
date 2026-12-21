import io
import json
import tempfile
import unittest
from contextlib import chdir
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import grape_history_report as grapes
import juggler_daily as daily
import repair_history as repair


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.hall = {"name": "A"}
        self.latest = {"id": "123", "url": "https://min-repo.com/123/", "label": "9/11(金)",
                       "date": date(2026, 9, 11)}
        self.first = self.row(1, diff=600)
        self.second = self.row(2)

    def row(self, unit, **changes):
        return daily.normalize({
            "hall": self.hall["name"], "date": self.latest["date"].isoformat(),
            "machine": "マイジャグラーV", "unit": unit, "report_url": self.latest["url"],
            "games": 3000, "bb": 7, "rb": 5, "diff": -650, **changes,
        }, from_source=True)

    def seed(self, *others):
        daily.write_history({daily.history_key(row): row for row in [self.first, *others]})
        grapes.append_history([repair.estimate({
            "hall": "A", "latest": self.latest, "rows": [repair.measurements(self.first)]
        })])

    def run_repair(self, responses=()):
        client = Mock()
        client.fetch.side_effect = list(responses)
        with patch("sys.argv", ["repair_history.py"]), patch.object(repair.report, "MinRepoClient", return_value=client):
            repair.main()
        status = json.loads(repair.STATUS.read_text(encoding="utf-8"))
        return status, client.fetch.call_args_list

    def test_json_retries_empty_or_malformed_response_once(self):
        for first in (io.BytesIO(b""), io.BytesIO(b"<html>"), TimeoutError("timeout")):
            with (
                self.subTest(response=first),
                patch.object(grapes, "urlopen", side_effect=[first, io.BytesIO(b'[{"id": 23}]')]) as request,
                patch.object(grapes.time, "sleep") as sleep,
                patch("sys.stderr", new_callable=io.StringIO),
            ):
                self.assertEqual(grapes.fetch_json(self.latest["url"]), [{"id": 23}])
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(5)

    def test_json_permanent_http_errors_do_not_retry(self):
        error = HTTPError(self.latest["url"], 404, "Not found", {}, None)
        with patch.object(grapes, "urlopen", side_effect=error) as request, self.assertRaisesRegex(RuntimeError, "404"):
            grapes.fetch_json(self.latest["url"])
        request.assert_called_once()

    def collect_grapes(self, halls, *args):
        config = {"halls": [{"name": name, "tag_url": f"https://min-repo.com/tag/{name}/"} for name in halls]}
        Path("config.json").write_text(json.dumps(config), encoding="utf-8")
        with (
            patch("sys.argv", ["grape_history_report.py", *args]),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            patch.object(grapes.report, "MinRepoClient") as client,
            self.assertRaises(SystemExit) as exit_status,
        ):
            client.return_value.fetch.return_value = ""
            grapes.main()
        return exit_status.exception.code, errors.getvalue()

    def test_api_failure_is_bounded_and_other_halls_are_saved(self):
        success = repair.estimate({"hall": "B", "latest": self.latest, "rows": [repair.measurements(self.second)]})
        with (
            patch.object(grapes, "list_reports_from_tag", side_effect=[[], [self.latest]]),
            patch.object(grapes, "original_find_latest_report", side_effect=RuntimeError),
            patch.object(grapes, "urlopen", side_effect=[io.BytesIO(b""), io.BytesIO(b"<html>")]) as request,
            patch.object(grapes.time, "sleep") as sleep,
            patch.object(grapes, "collect_hall_report", return_value=success),
        ):
            code, errors = self.collect_grapes(["A", "B"])
        self.assertEqual((code, request.call_count, sleep.call_count), (2, 2, 1))
        self.assertIn("A / 掲載日APIの取得失敗", errors)
        self.assertEqual([(r["hall"], r["diff"]) for r in grapes.load_history()], [("B", "-650")])
        self.assertTrue(grapes.REPORT_MD.exists())

    def test_backfill_stops_failed_hall_and_continues_with_next_hall(self):
        success = repair.estimate({"hall": "B", "latest": self.latest, "rows": [repair.measurements(self.second)]})
        with (
            patch.object(grapes, "list_reports_from_tag", return_value=[self.latest]),
            patch.object(grapes, "collect_hall_report", side_effect=[RuntimeError("G数不明"), success]),
        ):
            code, errors = self.collect_grapes(["A", "B"], "--backfill-days", "90")
        self.assertEqual(code, 2)
        self.assertIn("A 2026-09-11 / G数不明", errors)
        self.assertEqual([r["hall"] for r in grapes.load_history()], ["B"])

    def test_failed_latest_date_is_reported_even_when_earlier_day_is_available(self):
        newer = dict(self.latest, date=date(2026, 9, 12))
        success = repair.estimate({"hall": "A", "latest": self.latest, "rows": [repair.measurements(self.second)]})
        with (
            patch.object(grapes, "list_reports_from_tag", return_value=[self.latest, newer]),
            patch.object(grapes, "collect_hall_report", side_effect=[RuntimeError("BB不明"), success]),
        ):
            code, errors = self.collect_grapes(["A"])
        self.assertEqual(code, 2)
        self.assertIn("2026-09-11 を使用", errors)
        self.assertIn("2026-09-12", errors)
        self.assertEqual([r["date"] for r in grapes.load_history()], ["2026-09-11"])

    def test_total_failure_preserves_history_and_does_not_rebuild_report(self):
        self.seed()
        before = grapes.HISTORY_CSV.read_bytes()
        with patch.object(grapes, "list_reports_from_tag", side_effect=TimeoutError("timeout")):
            code, errors = self.collect_grapes(["A", "B"])
        self.assertEqual(code, 1)
        self.assertIn("A / timeout", errors)
        self.assertIn("B / timeout", errors)
        self.assertEqual(grapes.HISTORY_CSV.read_bytes(), before)
        self.assertFalse(grapes.REPORT_MD.exists())

    def test_local_negative_needs_no_network_and_completed_days_are_not_repeated(self):
        # A negative unit missing from an older positive-only report, and a
        # different date available solely in the daily history.
        self.seed(self.second, self.row(2, date="2026-09-12", report_url=""))
        status, calls = self.run_repair()
        self.assertEqual((status["local_reports"], calls), (2, []))
        self.assertEqual(sorted(row["diff"] for row in grapes.load_history()), ["-650", "-650", "600"])
        status, calls = self.run_repair()
        self.assertEqual((status["local_reports"], status["total_reports"], calls), (0, 0, []))

    def test_one_machine_request_can_complete_two_negative_units_without_replacing_confirmed_diff(self):
        self.seed(self.row(2, bb="", rb=""), self.row(3, bb="", rb=""))
        source = """
        <table><tr><th>台番</th><th>差枚</th><th>G数</th><th>BB</th><th>RB</th></tr>
        <tr><td>1</td><td>900</td><td>3000</td><td>10</td><td>7</td></tr>
        <tr><td>2</td><td>-</td><td>3000</td><td>0</td><td>5</td></tr>
        <tr><td>3</td><td>-650</td><td>3000</td><td>6</td><td>0</td></tr>
        </table>"""
        status, calls = self.run_repair([source])
        self.assertEqual(status["state"], "complete")
        self.assertEqual(len(calls), 1)
        self.assertIn("?kishu=", calls[0].args[0])
        self.assertEqual([(r["unit"], r["diff"], r["bb"], r["rb"]) for r in grapes.load_history()],
                         [("1", "600", "7", "5"), ("2", "-650", "0", "5"), ("3", "-650", "6", "0")])
        self.assertEqual(self.run_repair()[1], [])

    def test_conflicting_game_totals_do_not_misassign_bonuses_or_count_as_complete(self):
        self.seed(self.row(2, bb="", rb=""))
        machine_page = """
        <table><tr><th>台番</th><th>差枚</th><th>G数</th><th>BB</th><th>RB</th></tr>
        <tr><td>2</td><td>-</td><td>4800</td><td>12</td><td>8</td></tr></table>"""
        status, calls = self.run_repair([machine_page, "<html></html>"])
        self.assertEqual(status["state"], "partial")
        self.assertEqual(status["processed"], 0)
        self.assertIn("?num=2", calls[-1].args[0])
        self.assertEqual(len(grapes.load_history()), 1)
        self.assertEqual(daily.load_history()[daily.history_key(self.second)]["bb"], "")

    def test_no_retry_for_confirmed_no_play_or_nonpositive_grape_count(self):
        self.seed(self.row(2, games=0, diff=0, bb="", rb=""),
                  self.row(3, games=1, diff=-3, bb=0, rb=0),
                  self.row(4, date="2026-09-12", bb="", rb=""))
        status, calls = self.run_repair()
        self.assertEqual((status["local_reports"], status["total_reports"], calls), (0, 0, []))

    def test_offline_report_excludes_positive_only_day_until_negative_is_repaired(self):
        self.seed(self.second)
        with patch("sys.argv", ["grape_history_report.py", "--skip-fetch"]):
            grapes.main()
            self.assertIn("欠損のため除外した店舗日: 1", grapes.REPORT_MD.read_text(encoding="utf-8"))
            self.run_repair()
            grapes.main()
            updated = grapes.REPORT_MD.read_text(encoding="utf-8")
            self.assertIn("履歴行数: 2", updated)
            self.assertIn("欠損のため除外した店舗日: 0", updated)

    def test_followup_uses_the_next_valid_date_at_the_same_hall_and_unit(self):
        base = self.row(2)
        base["grade"] = "設定6以上目安"
        other = self.row(2, date="2026-09-12", hall="別店")
        next_day = self.row(2, date="2026-09-14", machine="ネオアイムジャグラー")
        later = self.row(2, date="2026-09-15")
        analysis = grapes.analyze([later, base, other, next_day], 0, 500)
        self.assertEqual(analysis["targets"][0]["next"], next_day)

    def test_local_only_preserves_daily_and_status_even_with_unresolved_dates(self):
        self.seed(self.row(2, bb="", rb=""), self.row(3, date="2026-09-12"))
        before = daily.HISTORY_CSV.read_bytes()
        with patch("sys.argv", ["repair_history.py", "--local-only"]), patch.object(repair.report, "MinRepoClient") as client:
            repair.main()
            client.assert_not_called()
        self.assertFalse(repair.STATUS.exists())
        self.assertEqual(daily.HISTORY_CSV.read_bytes(), before)
        self.assertEqual([r["unit"] for r in grapes.load_history()], ["1", "3"])

    def test_summary_only_repair_preserves_saved_bonus_counts(self):
        self.seed(self.row(2, diff=None))
        source = """
        <table><tr><th>機種</th><th>台番</th><th>差枚</th><th>G数</th></tr>
        <tr><td>マイジャグラーV</td><td>1</td><td>600</td><td>3000</td></tr>
        <tr><td>マイジャグラーV</td><td>2</td><td>-650</td><td>3000</td></tr></table>"""
        status, calls = self.run_repair([source])
        self.assertEqual(status["restored_negative_rows"], 1)
        self.assertEqual(status["incomplete_hall_dates"], 0)
        self.assertEqual(len(calls), 1)
        row = grapes.load_history()[-1]
        self.assertEqual((row["diff"], row["bb"], row["rb"]), ("-650", "7", "5"))
        self.assertEqual(self.run_repair()[1], [])


if __name__ == "__main__":
    unittest.main()
