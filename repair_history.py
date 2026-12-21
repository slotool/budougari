"""Re-fetch legacy zeroes and incomplete grape reports with resumable checkpoints."""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

import grape_formula
import grape_history_report as grapes
import juggler_daily as daily
import latest_grape_report_impl as report

STATUS = Path("data/history_repair_status.json")


def group_days(rows):
    by_day = defaultdict(list)
    for row in rows.values():
        by_day[(row["hall"], row["date"])].append(row)
    return by_day


def measurements(row):
    return {**row, **{key: report.parse_int(row.get(key)) for key in ("games", "diff", "unit", "bb", "rb")}}


def missing_grapes(values, grape_keys):
    """Complete reports locally, or request details for a partially stored day.

    An uncomputable denominator is not a missing measurement. Days saved
    only as daily summaries do not require per-machine network requests.
    """
    for row in values:
        if daily.history_key(row) in grape_keys or row["games"] == 0:
            continue
        if grapes.missing_estimate(row):
            return True
    return False


def plan_repairs(by_day, grape_rows, catalog):
    grape_keys = {grapes.history_key(row) for row in grape_rows}
    grape_days = {(row["hall"], row["date"]) for row in grape_rows}
    catalog_by_day = {(hall, item["date"]): item for hall, items in catalog.get("halls", {}).items() for item in items}
    candidates, local, unavailable = [], [], []
    for hall, day in sorted(by_day, key=lambda key: (key[1], key[0]), reverse=True):
        values = [measurements(row) for row in by_day[(hall, day)]]
        needs_summary = bool(report.missing_diff_rows(values))
        needs_details = any(grapes.needs_details(row) for row in values)
        if not needs_summary:
            if needs_details and (hall, day) not in grape_days:
                continue
            if not missing_grapes(values, grape_keys):
                continue
        item = catalog_by_day.get((hall, day))
        if item:
            latest = dict(item, date=date.fromisoformat(day))
        else:
            url = next((row["report_url"] for row in values if row.get("report_url")), "")
            if not url and needs_details:
                unavailable.append([hall, day])
                continue
            latest = {"url": url, "id": urlparse(url).path.strip("/").split("/")[0],
                      "date": date.fromisoformat(day), "label": values[0].get("label") or day}
        if needs_details:
            candidates.append(({"name": hall}, latest))
        else:
            local.append({"hall": hall, "latest": latest, "rows": [r for r in values if daily.history_key(r) not in grape_keys]})
    return candidates, local, unavailable


def repair_candidates(rows, grape_rows, catalog):
    candidates, _, unavailable = plan_repairs(group_days(rows), grape_rows, catalog)
    return candidates, unavailable


def recover_day(client, hall, latest, saved, *, require_grapes):
    values = [measurements(row) for row in saved]
    if report.missing_diff_rows(values):
        fetched = daily.collect_summary_report(client, hall, latest)
        old = {(row["machine"], row["unit"]): row for row in values}
        fresh = {(row["machine"], row["unit"]): row for row in fetched["rows"]}
        if old.keys() - fresh.keys():
            raise RuntimeError("取得した機種と台番が保存済み台構成と異なるため更新を保留")
        for key, row in old.items():
            grapes.merge_details(row, fresh[key])
        values.extend(row for key, row in fresh.items() if key not in old)
    report.require_complete_diffs(values, str(latest["url"]))
    if require_grapes:
        grapes.fill_details(client, latest, values)
    return {"hall": hall["name"], "latest": latest, "rows": values}


def estimate(result):
    for row in result["rows"]:
        row.update(grape_formula.estimate_grape_by_play_levels(row))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=5)
    parser.add_argument("--max-reports", type=int, default=20)
    parser.add_argument("--checkpoint-every", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--local-only", action="store_true", help="既存の差枚・G数・BB/RBだけでぶどう履歴を補完する")
    args = parser.parse_args()
    if args.delay < 0 or args.max_reports < 1 or args.checkpoint_every < 1:
        parser.error("delay >= 0, max-reports >= 1, checkpoint-every >= 1 are required")
    rows = daily.load_history()
    daily.add_latest_export(rows)
    catalog = json.loads(daily.REPORT_CATALOG_JSON.read_text(encoding="utf-8")) if daily.REPORT_CATALOG_JSON.exists() else {}
    by_day = group_days(rows)
    grape_rows = grapes.load_history()
    grape_days = {(row["hall"], row["date"]) for row in grape_rows}
    candidates, local, unavailable = plan_repairs(by_day, grape_rows, catalog)
    print(f"repair candidates={len(candidates)} local_reports={len(local)} missing_urls={len(unavailable)}", flush=True)
    if args.dry_run:
        return
    if args.local_only:
        if local:
            grapes.append_history([estimate(result) for result in local])
        return
    client = report.MinRepoClient(args.delay)
    status = {"state": "running", "total_reports": len(candidates) + len(unavailable), "processed": 0,
              "local_reports": len(local),
              "restored_negative_rows": 0, "verified_zero_rows": 0, "failed": [], "missing_urls": unavailable}
    pending_grapes = [estimate(result) for result in local]

    def checkpoint():
        daily.write_history(rows)
        if pending_grapes:
            grapes.append_history(pending_grapes)
            pending_grapes.clear()
        status["incomplete_hall_dates"] = len(daily.incomplete_hall_dates(rows))
        status["updated_at"] = datetime.now(report.JST).isoformat()
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")

    checkpoint()
    try:
        for hall, latest in candidates[:args.max_reports]:
            try:
                key = (hall["name"], latest["date"].isoformat())
                saved = by_day[key]
                result = recover_day(client, hall, latest, saved, require_grapes=key in grape_days)
                old = {(r["machine"], str(r["unit"])): r for r in saved}
                for row in result["rows"]:
                    before = old.get((row["machine"], str(row["unit"])))
                    if before and before["diff_status"] in {"legacy_zero", "missing"}:
                        status["restored_negative_rows"] += int((row.get("diff") or 0) < 0)
                        status["verified_zero_rows"] += int(row.get("diff") == 0)
                daily.add_collected_result(rows, result)
                if not any(grapes.needs_details(row) for row in result["rows"]):
                    pending_grapes.append(estimate(result))
                status["processed"] += 1
                print(f"repaired {status['processed']}/{len(candidates)} {hall['name']} {latest['date']} negatives_restored={status['restored_negative_rows']}", flush=True)
            except RuntimeError as exc:
                status["failed"].append({"hall": hall["name"], "date": latest["date"].isoformat(), "error": str(exc)})
                print(f"repair deferred: {hall['name']} {latest['date']} {exc}", flush=True)
                if len(status["failed"]) >= 3:
                    break
            if status["processed"] % args.checkpoint_every == 0:
                checkpoint()
    finally:
        status["state"] = "partial" if status["processed"] < len(candidates) or unavailable else "complete"
        checkpoint()
    print(json.dumps(status, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
