import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import date, datetime, timedelta
from unittest.mock import patch

import juggler_daily as daily


class DataIntegrityTests(unittest.TestCase):
    def row(self, **changes):
        return {"hall": "A", "date": "2026-09-01", "machine": "マイジャグラーV",
                "unit": 1, "games": 2000, "diff": -700, **changes}

    def test_missing_diff_stays_missing_and_is_not_a_miss(self):
        for diff in (None, "", "-"):
            row = daily.normalize(self.row(diff=diff), from_source=True)
            self.assertEqual((row["diff"], row["hit"], row["payout_rate"]), ("", "", ""))

    def test_real_zero_and_low_activity_negative_are_preserved(self):
        self.assertEqual(daily.normalize(self.row(diff=0), from_source=True)["diff"], 0)
        self.assertEqual(daily.normalize(self.row(diff=-50, games=30), from_source=True)["diff"], -50)
        self.assertEqual(daily.normalize(self.row(diff=None, games=0), from_source=True)["diff"], 0)

    def test_legacy_zero_requires_verification_but_does_not_recur(self):
        legacy = daily.normalize(self.row(diff=0))
        self.assertEqual((legacy["diff"], legacy["diff_status"]), ("", "legacy_zero"))
        self.assertEqual(daily.normalize(legacy)["diff"], "")
        actual = daily.normalize(self.row(diff=0), from_source=True)
        self.assertEqual(daily.normalize(actual)["diff"], 0)

    def test_incomplete_day_cannot_train_on_only_its_winners(self):
        rows = [daily.normalize(self.row(diff=None)), daily.normalize(self.row(unit=2, diff=1000)),
                daily.normalize(self.row(date="2026-09-02"))]
        history = {daily.history_key(row): row for row in rows}
        self.assertEqual([row["date"] for row in daily.typed_rows(history)], ["2026-09-02"])

    def test_partial_report_does_not_modify_history(self):
        history = {}
        result = {"hall": "A", "latest": {"url": "https://min-repo.com/1/"},
                  "rows": [self.row(), self.row(unit=2, diff=None)]}
        with self.assertRaises(RuntimeError):
            daily.add_collected_result(history, result)
        self.assertEqual(history, {})

    def test_partial_export_skips_whole_hall_and_keeps_verified_rows(self):
        previous = daily.normalize(self.row(), from_source=True)
        saved = {daily.history_key(previous): previous}
        for invalid in [dict(diff=""), dict(games=""), dict(games=-1)]:
            export = [self.row(diff=1234), self.row(unit=2, **invalid), self.row(hall="B")]
            with patch.object(daily, "read_csv", return_value=export):
                daily.add_latest_export(saved)
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[daily.history_key(previous)]["diff"], -700)

    def test_stale_grape_snapshot_cannot_confirm_diff(self):
        old = self.row(diff=0, unit="1")
        source = self.row(games=2001, unit="1", bb=9)
        with patch.object(daily, "read_csv", side_effect=[[old], [source]]), patch.object(Path, "exists", return_value=True):
            restored = next(iter(daily.load_history().values()))
        self.assertEqual((restored["diff"], restored["bb"]), ("", ""))

    def test_repeat_evaluation_with_missing_bonuses_is_stable(self):
        day = date(2026, 9, 1)
        row = dict(sample_row(day, 1, -700), bb=None, rb=None)
        pick = dict(hall=row["hall"], prediction_date=row["date"], machine=row["machine"], unit="1")
        confirmed = daily.evaluate_predictions([pick], [row])[0]
        confirmed["evaluated_at"] = "first"
        self.assertEqual(daily.evaluate_predictions([confirmed], [row])[0], confirmed)

    def test_replay_and_rerun_do_not_replace_saved_forecasts(self):
        day = date(2026, 1, 2)
        old = dict(hall="A", prediction_date=day.isoformat(), machine="M", unit="1",
                   rank="1", score="10", source_date="2026-01-01", created_at="2026-01-02 08:00:00+0900")
        new = dict(old, unit="2")
        self.assertEqual(daily.publishable_picks([old], [new], day), [old])
        with TemporaryDirectory() as temp:
            path = Path(temp) / "picks.csv"
            daily.update_predictions([old], [new], [sample_row(day, 1, 1200)], day, path)
            self.assertEqual(daily.read_csv(path)[0]["unit"], "1")

    def test_empty_catalog_retries_before_giving_up(self):
        hall = {"name": "A", "tag_url": "https://min-repo.com/tag/A/"}
        client = daily.report.MinRepoClient(0)
        valid = '<table><tr><th>日付</th></tr><tr><td><a href="/1/">2026/9/1(火)</a></td></tr></table>'
        with patch.object(client, "fetch", side_effect=["", valid, ""]) as fetch:
            results, _ = daily.list_reports_catalog(client, hall, date(2026, 9, 2), 10)
        self.assertEqual(len(results), 1)
        self.assertEqual(fetch.call_count, 3)

    def test_before_cutoff_only_a_newer_source_can_change_the_record(self):
        target = date(2026, 2, 20)
        clock = datetime(2026, 2, 20, 9, 59, tzinfo=daily.JST)
        original = dict(hall="A", prediction_date=target.isoformat(), source_date="2026-02-18")
        older = dict(original, source_date="2026-02-17")
        newer = dict(original, source_date="2026-02-19")
        self.assertEqual(daily.publishable_picks([original], [older], target, clock), [original])
        self.assertEqual(daily.publishable_picks([original], [newer], target, clock), [newer])
        self.assertEqual(daily.publishable_picks([original], [newer], target, clock.replace(hour=10)), [original])

    def test_independent_controls_replace_live_predictions_only_for_matching_hall_day(self):
        live = dict(hall="A", prediction_date="2026-02-20", unit="10")
        control = dict(live, unit="11")
        other = dict(live, hall="B")
        earlier = dict(live, prediction_date="2026-02-19")
        self.assertEqual(daily.control_history([live, other, earlier], [control]), [other, earlier, control])

    def test_unavailable_catalog_does_not_suppress_other_halls(self):
        config = {"halls": [{"name": "A"}, {"name": "B"}]}
        latest = dict(date=date(2026, 9, 1), url="https://min-repo.com/1/", label="9/1")
        with TemporaryDirectory() as temp, \
                patch.object(daily, "CATALOG_DEBUG_JSON", Path(temp) / "debug.json"), \
                patch.object(daily, "load_report_catalog", return_value={}), \
                patch.object(daily, "list_reports_catalog", side_effect=[RuntimeError("empty"), ([latest], {})]), \
                patch.object(daily, "collect_summary_report", return_value={
                    "hall": "B", "latest": latest, "rows": [self.row(hall="B")]}):
            records = {}
            self.assertEqual(daily.collect_missing(records, config, 0, 365, 50), 1)
            self.assertEqual(next(iter(records.values()))["hall"], "B")

    def test_corrected_results_refresh_existing_evaluations(self):
        previous = {"hall": "A", "prediction_date": "2026-09-01", "machine": "マイジャグラーV",
                    "unit": "1", "result_diff": "0", "result_hit": "0"}
        row = daily.normalize(self.row(), from_source=True)
        updated = daily.evaluate_predictions([previous], [row])[0]
        self.assertEqual(updated["result_diff"], -700)
        cleared = daily.evaluate_predictions([previous], [], {("A", "2026-09-01")})[0]
        self.assertEqual(cleared["result_hit"], "")

    def test_other_halls_do_not_change_feedback(self):
        own = [{"hall": "A", "result_hit": 1, "result_diff": 900, "reasons": "前日凹み: 当たり"}] * 10
        other = [{"hall": "B", "result_hit": 0, "result_diff": -1500, "reasons": "前日凹み: 当たり"}] * 40
        self.assertEqual(daily.feedback_for_hall(own, "A"), daily.feedback_for_hall(own + other, "A"))

    def test_individual_page_recovers_negative_when_machine_page_is_incomplete(self):
        rows = [{"machine": "マイジャグラーV", "unit": 1, "games": 2000, "diff": None}]
        html = '<table><tr><th>機種</th><th>差枚</th><th>G数</th></tr><tr><td>マイジャグラーV</td><td>-797</td><td>2000</td></tr></table>'
        client = daily.report.MinRepoClient(0)
        with patch.object(client, "fetch", side_effect=["<html></html>", html]):
            daily.report.fill_missing_diffs(client, {"id": "1"}, rows)
        self.assertEqual(rows[0]["diff"], -797)


def sample_row(day: date, unit: int, diff: int) -> dict[str, object]:
    return {
        "hall": "テスト店",
        "date": day.isoformat(),
        "day": day,
        "weekday": day.weekday(),
        "day_digit": day.day % 10,
        "unit_digit": unit % 10,
        "machine": "テストジャグラー",
        "unit": str(unit),
        "games": 3000,
        "diff": diff,
        "bb": 10,
        "rb": 10,
        "hit": daily.is_hit(3000, diff),
    }


class TemporalFeatureTests(unittest.TestCase):
    def test_replacement_starts_new_streak_and_separate_unit_totals(self):
        start = date(2026, 1, 1)
        rows = [sample_row(start + timedelta(days=i), 10, -1500) for i in range(14)]
        changed = dict(sample_row(start + timedelta(days=14), 10, 2000), machine="新ジャグラー")
        returned = sample_row(start + timedelta(days=15), 10, 0)
        history = rows + [changed, returned]
        for row in daily.temporal_feature_rows(history)[-2:]:
            self.assertNotIn("lag1_diff", row["_auto_numeric"])
            self.assertNotIn("roll14_diff", row["_auto_numeric"])
            self.assertNotIn("hit_gap", row["_auto_numeric"])
        totals = daily.build_feature_stats(history)
        new_key = ("テスト店", "新ジャグラー", "10")
        self.assertEqual(totals["unit"][new_key].count, 1)
        self.assertEqual(totals["unit_weekday"][(*new_key, changed["weekday"])].hits, 1)
        self.assertEqual(totals["unit_digit"][(*new_key, changed["day_digit"])].avg_diff, 2000)

    def test_target_only_preserves_context_and_long_gaps(self):
        start = date(2026, 1, 1)
        target = start + timedelta(days=20)
        rows = [sample_row(start + timedelta(days=i), unit, 1500 if i == 0 else -500 * unit)
                for i in range(20) for unit in (1, 2, 3)]
        candidates = rows[-3:]
        expected = daily.temporal_feature_rows(rows + [sample_row(target, unit, 0) for unit in (1, 2, 3)])[-3:]
        actual = daily.target_short_features(rows + [sample_row(target, 2, 5000)], candidates, target)
        for row in expected:
            candidate = actual[("テスト店", row["unit"])]
            self.assertEqual(candidate["_short_features"], row["_short_features"])
            self.assertEqual(candidate["_auto_numeric"], row["_auto_numeric"])
            self.assertEqual(candidate["_auto_numeric"]["hit_gap"], 20)

    def test_recent_window_includes_exactly_120_calendar_days_per_hall(self):
        start = date(2026, 1, 1)
        rows = [dict(sample_row(start + timedelta(days=i + shift), 1, -800), hall=hall)
                for hall, shift in (("A", 0), ("B", 200)) for i in range(121)]
        *_, recent, _ = daily.build_learned_feature_stats(rows)
        for hall in ("A", "B"):
            self.assertEqual(recent["hall"][(hall, "lag1_down__unit_tail_1")].count, 120)

    def test_analysis_rejects_recent_reversal_for_both_rule_types(self):
        start = date(2026, 1, 1)
        rows = [sample_row(start + timedelta(days=i), 1, 1500 if i % 4 == 0 else -1000)
                for i in range(200)]
        strong = daily.Stats(count=50, hits=30, diff_sum=30000)
        weak = daily.Stats(count=15, hits=0, diff_sum=-10000)
        all_time = {"hall": {("テスト店", key): strong for key in ("stable", "reversed")}}
        recent = {"hall": {("テスト店", "reversed"): weak}}
        labels = {"stable": "安定した複合", "reversed": "逆行した複合"}
        singles = {"テスト店": [{"id": "stable", "label": "安定した単独"},
                              {"id": "reversed", "label": "逆行した単独"}]}
        learned = ({"hall": {}}, {}, all_time, labels, all_time, singles, recent, recent)
        with patch.object(daily, "build_learned_feature_stats", return_value=learned):
            report = daily.render_analysis(rows, 0)
        self.assertIn("安定した単独", report)
        self.assertIn("安定した複合", report)
        self.assertNotIn("逆行した単独", report)
        self.assertNotIn("逆行した複合", report)

    def test_scoring_and_reporting_share_only_matching_history(self):
        start = date(2026, 1, 1)
        rows = [sample_row(start + timedelta(days=i), 1, -1000) for i in range(16)]
        cache = {}
        with patch.object(daily, "build_learned_feature_stats", wraps=daily.build_learned_feature_stats) as stats:
            daily.make_legacy_picks(rows, start + timedelta(days=16), learned_by_hall=cache)
            daily.render_analysis(rows, 0, learned_by_hall=cache)
            self.assertEqual(stats.call_count, 1)
            daily.make_legacy_picks(rows, start + timedelta(days=15), learned_by_hall=cache)
            self.assertEqual(stats.call_count, 2)

    def test_hit_requires_games_and_diff_thresholds(self) -> None:
        self.assertEqual(daily.is_hit(1999, 1000), 0)
        self.assertEqual(daily.is_hit(2000, 999), 0)
        self.assertEqual(daily.is_hit(2000, 1000), 1)

    def test_current_outcome_does_not_change_prior_features(self) -> None:
        start = date(2026, 1, 1)
        history = [sample_row(start + timedelta(days=i), 1, -700 + i * 50) for i in range(14)]
        target_day = start + timedelta(days=14)
        losing = daily.temporal_feature_rows(history + [sample_row(target_day, 1, -3000)])[-1]
        winning = daily.temporal_feature_rows(history + [sample_row(target_day, 1, 3000)])[-1]
        self.assertEqual(losing["_short_features"], winning["_short_features"])

    def test_machine_worst_features_cover_lags_and_rolling_windows(self) -> None:
        start = date(2026, 1, 1)
        rows = []
        for i in range(14):
            day = start + timedelta(days=i)
            rows.append(sample_row(day, 1, -1000 - i * 10))
            rows.append(sample_row(day, 2, 1000 + i * 10))
        target_day = start + timedelta(days=14)
        rows.extend([sample_row(target_day, 1, 0), sample_row(target_day, 2, 0)])

        target_rows = [row for row in daily.temporal_feature_rows(rows) if row["day"] == target_day]
        by_unit = {row["unit"]: {item[0] for item in row["_short_features"]} for row in target_rows}

        self.assertIn("lag1_worst", by_unit["1"])
        self.assertIn("lag2_worst", by_unit["1"])
        self.assertIn("lag3_worst", by_unit["1"])
        for window in daily.SHORT_WINDOWS:
            self.assertIn(f"roll{window}_worst", by_unit["1"])
            self.assertIn(f"roll{window}_best", by_unit["2"])

    def test_answer_feedback_strengthens_hits_and_weakens_misses(self) -> None:
        predictions = []
        for index in range(10):
            predictions.append({
                "result_hit": 1,
                "result_diff": 1500,
                "reasons": "前日凹み: 当たり30% (100件)",
            })
            predictions.append({
                "result_hit": 0,
                "result_diff": -1500,
                "reasons": "前日好調: 当たり20% (100件)",
            })

        multipliers, _ = daily.prediction_feedback(predictions)

        self.assertGreater(multipliers["前日凹み"], 1.0)
        self.assertLess(multipliers["前日好調"], 1.0)
        self.assertGreaterEqual(multipliers["前日好調"], 0.75)
        self.assertLessEqual(multipliers["前日凹み"], 1.25)

    def test_automatic_features_combine_context_and_different_history_groups(self) -> None:
        row = sample_row(date(2026, 1, 8), 17, 0)
        row.update({
            "weekday": 3,
            "day_digit": 8,
            "unit_digit": 7,
            "_short_features": [
                ("lag1_down", "前日凹み", "lag_state"),
                ("roll7_worst", "7日差枚ワースト", "rolling_rank"),
            ],
        })
        labels = dict(daily.automatic_features(row))

        self.assertIn("lag1_down__weekday_3", labels)
        self.assertIn("lag1_down__roll7_worst", labels)
        self.assertIn("前日凹み", labels["lag1_down__weekday_3"])

    def test_discovered_contribution_requires_enough_positive_evidence(self) -> None:
        base = daily.Stats(count=100, hits=20, diff_sum=0)
        strong = daily.Stats(count=40, hits=16, diff_sum=24000)
        weak_sample = daily.Stats(count=10, hits=8, diff_sum=30000)

        accepted = daily.discovered_contribution(strong, base, "木曜 × 前日凹み", {})
        rejected = daily.discovered_contribution(weak_sample, base, "木曜 × 前日凹み", {})

        self.assertIsNotNone(accepted)
        self.assertIn("平均差枚+600", accepted[1])
        self.assertIsNone(rejected)

    def test_target_features_use_prediction_date_context(self) -> None:
        history_day = date(2026, 1, 6)
        target_day = date(2026, 1, 12)
        prior = sample_row(history_day, 17, -1000)
        candidate = sample_row(history_day, 17, -1000)

        target = daily.target_short_features([prior], [candidate], target_day)[("テスト店", "17")]

        self.assertEqual(target["weekday"], target_day.weekday())
        self.assertEqual(target["day_digit"], 2)
        labels = dict(daily.automatic_features(target))
        self.assertTrue(any("2の日" in label for label in labels.values()))
        self.assertFalse(any("6の日" in label for label in labels.values()))

    def test_single_conditions_are_derived_from_numeric_distribution(self) -> None:
        rows = []
        for value in range(100):
            row = sample_row(date(2026, 1, 1), value + 1, 0)
            row["_auto_numeric"] = {"lag1_diff": float(value * 100 - 5000)}
            rows.append(row)

        definitions = daily.build_auto_single_definitions(rows)
        labels = [str(item["label"]) for item in definitions["テスト店"]]

        self.assertTrue(any("前日差枚" in label and "以下" in label for label in labels))
        self.assertTrue(any("前日差枚" in label and "以上" in label for label in labels))

    def test_prior_store_machine_and_neighbor_context_is_attached(self) -> None:
        first = date(2026, 2, 1)
        rows = [
            sample_row(first, 10, -1000),
            sample_row(first, 11, -500),
            sample_row(first, 12, -1200),
            sample_row(first + timedelta(days=1), 11, 0),
        ]

        target = daily.temporal_feature_rows(rows)[-1]
        feature_ids = {item[0] for item in target["_short_features"]}

        self.assertIn("hall_lag1_weak", feature_ids)
        self.assertIn("machine_lag1_weak", feature_ids)
        self.assertIn("neighbors_both_down", feature_ids)
        self.assertEqual(target["_auto_numeric"]["neighbor_lag1_avg_diff"], -1100)

    def test_recent_reversal_rejects_old_automatic_pattern(self) -> None:
        base = daily.Stats(count=100, hits=20, diff_sum=0)
        strong_long = daily.Stats(count=100, hits=40, diff_sum=50000)
        recent_base = daily.Stats(count=40, hits=12, diff_sum=4000)
        weak_recent = daily.Stats(count=20, hits=2, diff_sum=-10000)

        item = daily.discovered_contribution(
            strong_long, base, "前回店舗全体弱め", {},
            recent_stats=weak_recent, recent_base=recent_base,
        )

        self.assertIsNone(item)

    def test_feedback_is_blended_separately_for_each_hall(self) -> None:
        predictions = []
        for _ in range(10):
            predictions.append({
                "hall": "A店", "result_hit": 1, "result_diff": 1000,
                "reasons": "前日凹み: 当たり30% (100件)",
            })
            predictions.append({
                "hall": "B店", "result_hit": 0, "result_diff": -1000,
                "reasons": "前日凹み: 当たり30% (100件)",
            })

        a_feedback = daily.feedback_for_hall(predictions, "A店")
        b_feedback = daily.feedback_for_hall(predictions, "B店")

        self.assertGreater(a_feedback["前日凹み"], b_feedback["前日凹み"])


    def test_wonderland_nishijin_special_days(self) -> None:
        special_days = (
            date(2026, 9, 1),
            date(2026, 9, 4),
            date(2026, 9, 11),
            date(2026, 9, 14),
        )
        for target in special_days:
            points, reasons = daily.rule_points("ワンダーランド西新", target, None)
            self.assertEqual(points, 3.0)
            self.assertIn(f"店舗ルール: {target.day % 10}の日", reasons)

        points, reasons = daily.rule_points("ワンダーランド西新", date(2026, 9, 2), None)
        self.assertEqual(points, 0.0)
        self.assertEqual(reasons, [])

    def test_plaza_nagahama_special_days(self) -> None:
        for target in (date(2026, 10, 4), date(2026, 10, 7), date(2026, 10, 14), date(2026, 10, 17)):
            points, reasons = daily.rule_points("プラザ長浜", target, None)
            self.assertEqual(points, 3.0)
            self.assertIn(f"店舗ルール: {target.day % 10}の日", reasons)

        points, reasons = daily.rule_points("プラザ長浜", date(2026, 10, 5), None)
        self.assertEqual(points, 0.0)
        self.assertEqual(reasons, [])

    def test_minrepo_browser_challenge_detection(self) -> None:
        client = daily.report.MinRepoClient(5)
        self.assertTrue(client._is_browser_challenge(""))
        self.assertTrue(client._is_browser_challenge("<html><head></head><body></body></html>"))
        self.assertTrue(client._is_browser_challenge("<script>action=w_scd_n&_ajax_nonce=abc123</script>"))
        self.assertFalse(client._is_browser_challenge("<html><body><table><tr><td>408</td></tr></table></body></html>"))

    def test_minrepo_browser_authentication_retries_empty_landing(self) -> None:
        client = daily.report.MinRepoClient(0)
        client.browser_path = "chrome"
        client.browser_profile = type("Profile", (), {"name": "unused"})()
        landing_results = iter(["", "<html><body>report</body></html>"])
        client._run_browser = lambda _url: next(landing_results)
        client._run_browser_result = lambda _url: ("<html><body>table</body></html>", 0, "")

        body = client._browser_fetch("https://min-repo.com/123/?kishu=all")

        self.assertIn("table", body)
        self.assertTrue(client.browser_profile_ready)

if __name__ == "__main__":
    unittest.main()
