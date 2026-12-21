import copy
import unittest
from datetime import date, timedelta

import hall_learning as learning


def history(hall="A", days=185):
    rows = []
    for i in range(days):
        day = date(2026, 1, 1) + timedelta(days=i)
        for unit in range(10):
            hit = (unit + i % 3) % 4 == 0
            rows.append({"hall": hall, "machine": "マイジャグラーV", "unit": str(unit),
                         "day": day, "date": day.isoformat(), "games": 3000,
                         "diff": 1000 if hit else -500, "hit": int(hit)})
    return rows


class HallLearningTests(unittest.TestCase):
    def test_current_outcome_is_not_used_as_a_feature(self):
        model = learning.HallHistory()
        past = history(days=2)
        for day in sorted({r["day"] for r in past}):
            model.observe([r for r in past if r["day"] == day], day)
        day = date(2026, 1, 3)
        before = model.features(past[:10], day)
        changed = model.features([dict(row, diff=9000, hit=1, games=10000) for row in past[:10]], day)
        for a, b in zip(before, changed):
            self.assertEqual(a["x"], b["x"])
            self.assertEqual(a["rate"], b["rate"])

    def test_other_halls_do_not_change_picks_or_validation(self):
        own = history(days=65)
        other = [dict(r, diff=-9000, hit=0) for r in history("B", days=65)]
        target = date(2026, 3, 20)
        picks, metrics = learning.make_picks(own, target)
        mixed, combined = learning.make_picks(own + other, target)
        self.assertEqual(picks, [r for r in mixed if r["hall"] == "A"])
        self.assertEqual(metrics["halls"]["A"], combined["halls"]["A"])
        self.assertFalse(metrics["halls"]["A"]["adopted"])
        self.assertIsNone(metrics["halls"]["A"]["test"]["hit_rate"])

    def test_half_life_selection_does_not_see_test_outcomes(self):
        a, b = ("M", "1"), ("M", "2")
        metric = {"actual": {a: {"hit": 1, "diff": 1000}, b: {"hit": 0, "diff": -200}},
                  "model": [a], "baseline": [b]}
        runs = {h: [dict(metric, date=str(i)) for i in range(120)] for h in learning.HALF_LIVES}
        before = learning.choose_half_life(runs)[0]
        altered = copy.deepcopy(runs)
        for value in altered[90][-60:]:
            value.update(model=[b])
        self.assertEqual(before, learning.choose_half_life(altered)[0])
        self.assertEqual(before, 90)
        altered[90][59].update(model=[b])
        self.assertNotEqual(before, learning.choose_half_life(altered)[0])

    def test_full_walk_forward_and_exclusion_of_machine_changes(self):
        target = date(2026, 8, 1)
        rows = history()
        for r in rows[-10:]:
            r["machine"] = "新機種"
        picks, metrics = learning.make_picks(rows, target)
        details = metrics["halls"]["A"]
        self.assertEqual(len(details["validation_dates"]), 60)
        self.assertEqual(len(details["test_dates"]), 60)
        self.assertLess(max(details["validation_dates"]), min(details["test_dates"]))
        self.assertLess(max(details["test_dates"]), rows[-1]["date"])
        self.assertEqual(details["test"]["count"], 120)
        self.assertEqual(len(picks), 2)
        self.assertTrue(all(r["machine"] == "新機種" for r in picks))
        self.assertFalse(details["adopted"])
        self.assertIn("比較不足", learning.render_validation(metrics))

    def test_future_rows_do_not_change_a_past_prediction(self):
        rows = history(days=65)
        target = date(2026, 2, 20)
        before = learning.make_picks([r for r in rows if r["day"] < target], target)
        self.assertEqual(before, learning.make_picks(rows, target))

    def test_machine_replacement_does_not_inherit_prior_machine_unit_stats(self):
        state = learning.HallHistory()
        row = history(days=1)[0]
        state.observe([row], row["day"])
        replaced = dict(row, machine="ネオアイムジャグラーEX", day=row["day"] + timedelta(days=1))
        self.assertIsNone(state.signals(replaced, replaced["day"])[0][0])
        state.observe([replaced], replaced["day"])
        self.assertIsNone(state.signals(row, replaced["day"] + timedelta(days=1))[0][0])

    def test_opposite_hall_patterns_produce_opposite_signs(self):
        def learn(repeat):
            model, state = learning.HallModel(30), learning.HallHistory()
            for i in range(20):
                day = date(2026, 1, 1) + timedelta(days=i)
                rows = []
                for unit in range(10):
                    hit = int((unit + (0 if repeat else i)) % 2 == 0)
                    rows.append(dict(unit=str(unit), machine="M", day=day, hit=hit,
                                     games=2000, diff=1500 if hit else -1000))
                model.learn(*learning.moments(state.features(rows, day)), day)
                state.observe(rows, day)
            return model.weights[0]
        self.assertGreater(learn(True), 0)
        self.assertLess(learn(False), 0)

    def test_midrank_ties_and_missing_values(self):
        self.assertEqual(learning.relative_ranks([None, 1, 1, 4]), [0, -.5, -.5, 1])
        self.assertEqual(learning.relative_ranks([None, None, 5]), [0, 0, 0])

    def test_saved_predictions_must_use_same_inputs_and_quotas(self):
        day = date(2026, 1, 3)
        previous = date(2026, 1, 2)
        picks = [dict(machine="M", unit=str(i), source_date=previous.isoformat(), score=i,
                      created_at="2026-01-03 08:59:00+0900") for i in [1, 2]]
        keys = [learning.key(p) for p in picks]
        valid = lambda p: learning.saved_keys(p, day, previous, keys, keys)
        self.assertEqual(valid(picks), keys[::-1])
        for change in [dict(created_at="2026-01-04"), dict(source_date="2026-01-01"),
                       dict(unit="2"), dict(machine="X")]:
            self.assertEqual(valid([dict(picks[0], **change), picks[1]]), [])
        self.assertEqual(valid(picks[:1]), [])

    def test_forward_comparison_uses_only_early_recorded_rankings(self):
        rows = history(days=2)[10:]
        published = [dict(machine=r["machine"], unit=r["unit"], hall="A", score=i,
                          prediction_date=r["date"], source_date="2026-01-01",
                          created_at="2026-01-02 09:59:00+0900") for i, r in enumerate(rows)]
        trial = published[:3]
        result = learning.forward_comparison("A", trial, published, rows)
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["other_hits"], sum(r["hit"] for r in rows[-3:]))
        trial[0] = dict(trial[0], created_at="2026-01-02 01:00:00+0000")
        self.assertEqual(learning.forward_comparison("A", trial, published, rows)["count"], 0)

    def test_adoption_needs_volume_confidence_and_average_diff(self):
        good = dict(count=200, paired_gain_lower=.01, hit_rate=.21, other_hit_rate=.18,
                    avg_diff=101, other_avg_diff=101)
        self.assertTrue(learning.improves(good))
        for change in (dict(count=199), dict(paired_gain_lower=0), dict(avg_diff=100), dict(hit_rate=.17)):
            self.assertFalse(learning.improves({**good, **change}))


if __name__ == "__main__":
    unittest.main()
