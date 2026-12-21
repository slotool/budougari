"""Walk-forward, hall-local ranking using only observations preceding each day."""
from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from statistics import mean, stdev

HALF_LIVES = (30, 90, 180)
WARMUP_DAYS = 60
VALIDATION_DAYS = 60
TEST_DAYS = 60
# Relative ranks are standardized within each machine family. Regress against
# that family's same-day residual, so a busy store cannot create spurious lift.
LABELS = (
    "前回差枚", "前回G数", "直近3回の平均差枚", "直近7回の平均差枚",
    "直近14回の平均差枚", "直近14回の稼働", "直近90回の稼働",
    "同じ日付末尾の稼働", "同じ曜日の稼働", "同じ日付末尾の的中率",
    "同じ曜日の的中率", "直近90回の的中率", "直近90回の平均差枚",
    "前回の隣接台差枚", "前回REG頻度", "前回合算頻度",
    "前回の機種内最下位", "前回の機種内首位", "7回平均の機種内最下位",
    "同じ日付末尾での台番末尾実績", "直近7回の的中率",
)
SIZE = len(LABELS)


def key(row):
    return str(row["machine"]), str(row["unit"])


def select(items, field):
    groups = defaultdict(list)
    for item in items:
        groups[item["row"]["machine"]].append(item)
    return [x for group in groups.values()
            for x in ranked(group, field)[:2 if len(group) >= 10 else 1]]


def ranked(items, field):
    return sorted(items, key=lambda i: (-i[field], int(i["row"]["unit"])))


def solve_ridge(matrix, rhs, penalty):
    """Positive-definite normal equations for the small fixed feature set."""
    n = len(rhs)
    lower = [[0.0] * n for _ in range(n)]
    result = list(rhs)
    for i in range(n):
        for j in range(i + 1):
            val = matrix[i][j] - sum(lower[i][k] * lower[j][k] for k in range(j))
            lower[i][j] = math.sqrt(val + penalty) if i == j else val / lower[j][j]
        result[i] = (result[i] - sum(lower[i][j] * result[j] for j in range(i))) / lower[i][i]
    for i in reversed(range(n)):
        result[i] = (result[i] - sum(lower[j][i] * result[j] for j in range(i + 1, n))) / lower[i][i]
    return result


class HallModel:
    """Exponentially weighted linear ranker. Scores are not probabilities."""
    def __init__(self, half_life):
        self.half_life = half_life
        self.matrix = [[0.0] * SIZE for _ in range(SIZE)]
        self.rhs = [0.0] * SIZE
        self.weights = [0.0] * SIZE
        self.last_day = None

    def learn(self, matrix, rhs, day):
        decay = 0.5 ** ((day - self.last_day).days / self.half_life) if self.last_day else 1.0
        for i in range(SIZE):
            self.rhs[i] = decay * self.rhs[i] + rhs[i]
            for j in range(i + 1):
                self.matrix[i][j] = decay * self.matrix[i][j] + matrix[i][j]
        self.weights = solve_ridge(self.matrix, self.rhs, 1000)
        self.last_day = day


def relative_ranks(values):
    """Midranks for ties. Missing measurements are neutral, not lowest."""
    counts = Counter(v for v in values if v is not None)
    n = sum(counts.values())
    if n < 2:
        return [0.0] * len(values)
    index = 0
    scaled = {}
    for value in sorted(counts):
        scaled[value] = (2 * index + counts[value] - n) / (n - 1)
        index += counts[value]
    return [scaled.get(v, 0.0) for v in values]


def moments(scored):
    # Call only after predictions for every unit and model have been frozen.
    matrix = [[0.0] * SIZE for _ in range(SIZE)]
    rhs = [0.0] * SIZE
    groups = defaultdict(list)
    for item in scored:
        groups[item["row"]["machine"]].append(item)
    for group in groups.values():
        base = sum(item["row"]["hit"] for item in group) / len(group)
        for item in group:
            error = item["row"]["hit"] - base
            x = item["x"]
            for i, value in enumerate(x):
                if not value:
                    continue
                rhs[i] += error * value
                line = matrix[i]
                for j in range(i + 1):
                    line[j] += value * x[j]
    return matrix, rhs


class HallHistory:
    def __init__(self):
        self.history = defaultdict(lambda: deque(maxlen=90))
        self.totals = {}
        self.previous = {}
        self.machines = {}
        self.days = 0

    def stats_at(self, key_, day):
        n, hits, last = self.totals.get(key_, (0, 0, day))
        decay = 0.5 ** ((day - last).days / 90)
        return n * decay, hits * decay

    def signals(self, row, day):
        machine, unit = key(row)
        digit = day.day % 10
        changed = self.machines.get(unit, machine) != machine
        history = [] if changed else list(self.history.get((machine, unit), ()))
        n, hits = self.stats_at(("hall",), day)
        base = (hits + 3) / (n + 20)
        def rate(key_, prior, weight):
            count, won = self.stats_at(key_, day)
            return (won + weight * prior) / (count + weight)
        machine_rate = rate(("machine", machine), base, 60)
        weekday = day.weekday()
        family_rate = (rate(("weekday", machine, weekday), machine_rate, 140)
                       + rate(("digit", machine, digit), machine_rate, 140)) / 2
        baseline = base if changed else rate(("unit", machine, unit), base, 30)
        if not history:
            return [None] * SIZE, baseline, family_rate
        last = history[-1]
        games = last["games"]
        like_digit = [i for i in history if i["day"].day % 10 == digit]
        like_weekday = [i for i in history if i["day"].weekday() == weekday]
        def average(part, field):
            return sum(i[field] for i in part) / len(part)
        avg_games = average(history, "games")
        def smoothed(part, field, prior):
            return (sum(i[field] for i in part) + 10 * prior) / (len(part) + 10) if part else None
        neighbors = [self.previous[(machine, str(u))]["diff"] for u in (int(unit)-1, int(unit)+1)
                     if (machine, str(u)) in self.previous]
        def recent(n, field):
            return average(history[-n:], field) if len(history) >= n else None
        rb, bb = last.get("rb"), last.get("bb")
        signals = [
            last["diff"], games, recent(3, "diff"), recent(7, "diff"),
            recent(14, "diff"), recent(14, "games"), avg_games,
            smoothed(like_digit, "games", avg_games), smoothed(like_weekday, "games", avg_games),
            smoothed(like_digit, "hit", machine_rate), smoothed(like_weekday, "hit", machine_rate),
            smoothed(history, "hit", machine_rate), smoothed(history, "diff", 0),
            sum(neighbors) / len(neighbors) if neighbors else None,
            (rb + 3) / (games + 1000) if rb is not None else None,
            (rb + bb + 7) / (games + 1000) if rb is not None and bb is not None else None,
            None, None, None,
            rate(("tail", int(unit) % 10, digit), base, 80), recent(7, "hit"),
        ]
        return signals, baseline, family_rate

    def features(self, inventory, day):
        grouped = defaultdict(list)
        for row in inventory:
            signals, baseline, rate = self.signals(row, day)
            grouped[row["machine"]].append(dict(row=row, signals=signals, baseline=baseline, rate=rate))
        items = []
        for group in grouped.values():
            ranks = [relative_ranks(column) for column in zip(*(i["signals"] for i in group))]
            for index, source, edge in ((16, 0, -1), (17, 0, 1), (18, 3, -1)):
                flags = [int(v == edge) for v in ranks[source]]
                fraction = sum(flags) / len(flags)
                ranks[index] = [flag - fraction for flag in flags]
            for idx, item in enumerate(group):
                item["x"] = [column[idx] for column in ranks]
                items.append(item)
        return items

    def observe(self, rows, day):
        self.previous = {key(r): r for r in rows}
        for row in rows:
            machine, unit = key(row)
            before = self.machines.get(unit)
            if before and before != machine:
                self.history.pop((before, unit), None)
                self.totals.pop(("unit", before, unit), None)
            self.machines[unit] = machine
            self.history[machine, unit].append(row)
            for k in (("hall",), ("machine", machine), ("unit", machine, unit),
                      ("weekday", machine, day.weekday()), ("digit", machine, day.day % 10),
                      ("tail", int(unit) % 10, day.day % 10)):
                count, wins = self.stats_at(k, day)
                self.totals[k] = count + 1, wins + row["hit"], day
        self.days += 1


def score(items, model):
    for item in items:
        item["score"] = item["rate"] + sum(w * x for w, x in zip(model.weights, item["x"]))
    return ranked(select(items, "score"), "score")


def saved_keys(saved, day, previous_day, inventory, selected):
    """Require identical information date, available units and machine quotas."""
    if not saved:
        return []
    try:
        if any(date.fromisoformat(p["source_date"]) != previous_day
               or date.fromisoformat(p["created_at"][:10]) > day for p in saved):
            return []
        keys = [key(p) for p in sorted(saved, key=lambda p: (-float(p["score"]), int(p["unit"])))]
    except (KeyError, TypeError, ValueError):
        return []
    if len(set(keys)) != len(keys) or not set(keys).issubset(inventory):
        return []
    if Counter(k[0] for k in keys) != Counter(k[0] for k in selected):
        return []
    return keys


def outcome(keys, actual):
    return (sum(actual[k]["hit"] for k in keys), sum(actual[k]["diff"] for k in keys))


def comparison(records, other="baseline", top=False):
    """Compare equal-sized selections in pairs. Cluster uncertainty by date."""
    n = hits = diff = theirs = their_diff = 0
    gains, dates = [], []
    for entry in records:
        left = entry["model"]
        right = entry[other]
        if not right or (top and len(left) < 3):
            continue
        if top:
            left, right = left[:3], right[:3]
        actual = entry["actual"]
        h, d = outcome(left, actual)
        hh, dd = outcome(right, actual)
        n += len(left)
        hits += h
        diff += d
        theirs += hh
        their_diff += dd
        gains.append((h - hh) / len(left))
        dates.append(entry["date"])
    lower = mean(gains) - 1.96 * stdev(gains) / math.sqrt(len(gains)) if len(gains) > 1 else -1.0
    return {"days": len(gains), "dates": dates, "count": n, "hits": hits,
            "hit_rate": hits / n if n else None, "avg_diff": diff / n if n else None,
            "other_hits": theirs, "other_hit_rate": theirs / n if n else None,
            "other_avg_diff": their_diff / n if n else None, "paired_gain_lower": lower}


def choose_half_life(runs):
    if len(runs[90]) < VALIDATION_DAYS + TEST_DAYS:
        return 90, [], []
    train = {half: entries[-VALIDATION_DAYS - TEST_DAYS:-TEST_DAYS] for half, entries in runs.items()}
    def performance(half):
        result = comparison(train[half])
        return result["hit_rate"], result["avg_diff"], half == 90
    best = max(train, key=performance)
    return best, train[best], runs[best][-TEST_DAYS:]


def improves(result):
    return (result["count"] >= 200 and result["paired_gain_lower"] > 0
            and result["hit_rate"] > result["other_hit_rate"]
            and result["avg_diff"] >= result["other_avg_diff"])


def forward_comparison(hall, trial, published, rows):
    """Only compare actual recorded picks, before the 10:00 JST cutoff on both sides."""
    jst = timezone(timedelta(hours=9))
    def by_day(records):
        grouped = defaultdict(list)
        for p in records:
            if p["hall"] == hall:
                grouped[p["prediction_date"]].append(p)
        return grouped

    def early(pick):
        try:
            timestamp = datetime.fromisoformat(pick["created_at"])
            cutoff = datetime.fromisoformat(pick["prediction_date"]).replace(hour=10, tzinfo=jst)
            return timestamp.tzinfo is not None and timestamp < cutoff
        except (KeyError, TypeError, ValueError):
            return False

    results = defaultdict(dict)
    proposed, archive = by_day(trial), by_day(published)
    for row in rows:
        if row["hall"] == hall and row["date"] in proposed:
            results[row["date"]][key(row)] = row
    records = []
    for day in sorted(results.keys() & archive.keys()):
        combined = proposed[day] + archive[day]
        if not all(early(p) and p["source_date"] < day for p in combined):
            continue
        if len({p["source_date"] for p in combined}) != 1 or len(proposed[day]) != 3:
            continue
        left = [key(p) for p in proposed[day]]
        right = [key(p) for p in sorted(archive[day], key=lambda p: (-float(p["score"]), int(p["unit"])))[:3]]
        if len(set(left)) != 3 or len(set(right)) != 3 or not set(left + right).issubset(results[day]):
            continue
        records.append({"date": day, "actual": results[day], "model": left, "incumbent": right})
    return comparison(records, "incumbent", True)


def explanation(item, model):
    weights = model.weights
    effects = sorted(((x * weights[i], i) for i, x in enumerate(item["x"])), reverse=True)
    labels = []
    for effect, i in effects:
        if effect <= 0 or len(labels) >= 2:
            break
        if i in (16, 17, 18) and item["x"][i] <= 0:
            continue
        value = item["signals"][i]
        name = LABELS[i]
        if value is not None:
            name += "上位" if item["x"][i] > 0 else "下位"
            if i in (0, 2, 3, 4, 13):
                name += f"（{value:+,.0f}枚）"
            if i in (1, 5, 6):
                name += f"（{value:,.0f}G）"
        labels.append(name)
    return " / ".join(labels) or "機種の曜日・日付末尾別実績"


def hall_picks(rows, target, predictions):
    by_day, saved = defaultdict(list), defaultdict(list)
    for row in rows:
        by_day[row["day"]].append(row)
    for p in predictions:
        saved[p["prediction_date"]].append(p)
    history = HallHistory()
    models = {half: HallModel(half) for half in HALF_LIVES}
    runs = {half: deque(maxlen=VALIDATION_DAYS + TEST_DAYS) for half in models}
    previous_day = None
    for day in sorted(by_day):
        # Freeze every score using the last available inventory before reading
        # today's results. On a changeover, train but skip the paired comparison.
        if history.days >= WARMUP_DAYS:
            items = history.features(history.previous.values(), day)
            estimates = {half: [key(i["row"]) for i in score(items, model)]
                         for half, model in models.items()}
            baseline = [key(i["row"]) for i in ranked(select(items, "baseline"), "baseline")]
            incumbent = saved_keys(saved[day.isoformat()], day, previous_day, history.previous, baseline)
        actual = {key(r): r for r in by_day[day]}
        if history.days >= WARMUP_DAYS and actual.keys() == history.previous.keys():
            for half in models:
                runs[half].append({"date": day.isoformat(), "actual": actual, "model": estimates[half],
                                   "baseline": baseline, "incumbent": incumbent})
            for item in items:
                item["row"] = actual[key(item["row"])]
        else:
            items = history.features(by_day[day], day)
        matrix, rhs = moments(items)
        for model in models.values():
            model.learn(matrix, rhs, day)
        history.observe(by_day[day], day)
        previous_day = day

    half, validation, test = choose_half_life({h: list(v) for h, v in runs.items()})
    simple, prior = comparison(test), comparison(test, "incumbent")
    adopted = improves(simple) and improves(prior)
    model = models[half]
    selected = score(history.features(history.previous.values(), target), model)
    picks, per_machine = [], Counter()
    for item in selected:
        row = item["row"]
        machine, unit = key(row)
        per_machine[machine] += 1
        picks.append({"prediction_date": target.isoformat(), "hall": row["hall"], "machine": machine,
                      "unit": unit, "rank": per_machine[machine], "score": round(item["score"] * 100, 3),
                      "reasons": explanation(item, model), "source_date": previous_day.isoformat()})
    main_factors = sorted(range(SIZE), key=lambda i: abs(model.weights[i]), reverse=True)[:3]
    details = {"training_days": history.days, "training_rows": len(rows), "half_life": half,
               "adopted": adopted, "method": "hall_model" if adopted else "existing_hall_rules",
               "latest_source_date": previous_day.isoformat(), "validation": comparison(validation),
               "validation_dates": [r["date"] for r in validation], "test_dates": simple["dates"],
               "test": simple, "incumbent_test": prior, "top3_test": comparison(test, "incumbent", True),
               "top3_baseline": comparison(test, "baseline", True), "top3": picks[:3],
               "weights": dict(zip(LABELS, model.weights)),
               "factors": [LABELS[i] + ("が高い" if model.weights[i] > 0 else "が低い")
                           if i not in (16, 17, 18) else LABELS[i] + ("を優先" if model.weights[i] > 0 else "を避ける")
                           for i in main_factors if model.weights[i]]}
    return picks, details


def make_picks(rows, target, predictions=()):
    groups = defaultdict(list)
    for row in rows:
        if row["day"] < target:
            groups[str(row["hall"])].append(row)
    picks, metrics = [], {}
    for hall in sorted(groups):
        hall_rows, details = hall_picks(groups[hall], target, [p for p in predictions if str(p.get("hall", "")) == hall])
        picks.extend(hall_rows)
        metrics[hall] = details
    return picks, {"target_date": target.isoformat(), "halls": metrics}


def render_validation(validation):
    halls = validation["halls"]
    lines = ["## 店舗別の時系列検証", "",
             "的中条件は2,000G以上かつ差枚+1,000枚以上。前の掲載日の台構成を使い、結果は次回から学習します。台構成の変わった日は比較から外します。",
             "最初の60掲載日を学習した後、直近の比較可能な120日を前後に分けます。前半60日で半減期を選び、後半60日で評価します。",
             "従来方式の保存予想は参照日・機種別の台数が一致する日のみ比較し、実績を修復後の値で再計算しています。過去の保存予想には当日午前10時以降の更新分も含みます。",
             "採用条件は台番実績と保存予想の双方に対して200台以上、日別的中率差の95%区間の下限がプラス、平均差枚が同等以上です。過去の検証結果であり、将来の的中や利益を保証しません。", "",
             "| 店舗 | 機種別の採用方式 | 半減期 | 学習で重みが大きい傾向 |",
             "|---|---|---:|---|"]
    for hall, details in halls.items():
        method = "店舗別学習" if details["adopted"] else "従来の採点を継続"
        lines.append(f"| {hall} | {method} | {details['half_life']}日 | {'、'.join(details['factors']) or '未集計'} |")
    for field, title, other in (
        ("incumbent_test", "機種別の全候補と保存予想の比較", "保存予想"),
        ("top3_test", "各店の上位3台と保存予想の得点上位3台の比較", "保存上位"),
        ("test", "機種別の全候補と同機種・同台番の実績順との比較", "台番実績"),
    ):
        lines.extend(["", f"### {title}", "",
                      f"| 店舗 | 日数 | 台数 | 学習的中率 | {other}的中率 | 学習平均差枚 | {other}平均差枚 |",
                      "|---|---:|---:|---:|---:|---:|---:|"])
        for hall, details in halls.items():
            x = details[field]
            if x["count"]:
                lines.append(f"| {hall} | {x['days']} | {x['count']} | {x['hit_rate']:.1%} | {x['other_hit_rate']:.1%} | {x['avg_diff']:+.0f}枚 | {x['other_avg_diff']:+.0f}枚 |")
            else:
                lines.append(f"| {hall} | 0 | 0 | 比較不足 | — | — | — |")
    lines.extend(["", "### 午前10時前に記録した上位3台の実績", "",
                  "従来方式と店舗別学習の両方を当日午前10時（日本時間）より前に保存し、同じ掲載日を参照した日のみ集計します。"])
    for hall, details in halls.items():
        x = details.get("forward_top3")
        if x and x["days"]:
            lines.append(f"- {hall}　{x['days']}日・{x['count']}台　学習 {x['hit_rate']:.1%}（{x['avg_diff']:+.0f}枚） / 従来方式 {x['other_hit_rate']:.1%}（{x['other_avg_diff']:+.0f}枚）")
        else:
            lines.append(f"- {hall}　事前記録の答え合わせ待ち")
    lines.extend(["", "### 店舗別学習の上位3台（比較用）", "",
                  "機種ごとに選出した候補を店舗内の得点順に並べた試算です。採用条件を満たしていない店舗では本予想と分けて検証します。上位・下位は同じ店の同機種内で比較しています。", "",
                  "| 店舗 | 参照日 | 順位 | 台番 | 機種 | 採点への主な寄与 |",
                  "|---|---|---:|---:|---|---|"])
    for hall, details in halls.items():
        for index, pick in enumerate(details["top3"], 1):
            lines.append(f"| {hall} | {pick['source_date']} | {index} | {pick['unit']} | {pick['machine']} | {pick['reasons']} |")
    return "\n".join(lines)
