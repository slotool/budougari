from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlparse
from urllib.request import Request, build_opener


BASE_URL = "https://min-repo.com"
JST = timezone(timedelta(hours=9))
REPLAY_DENOM = 7.298
WEEKDAY_INDEX = {"月": 0, "火": 1, "水": 2, "木": 3, "金": 4, "土": 5, "日": 6}
BROWSER_UA = os.environ.get(
    "MINREPO_USER_AGENT",
    (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 "
        "Mobile/15E148 Safari/604.1"
    ),
)


@dataclass(frozen=True)
class ModelSpec:
    key: str
    display: str
    big_payout: int
    reg_payout: int
    grape_denoms: tuple[float, float, float, float, float, float]
    cherry_denom: float
    bell_denom: float
    pierrot_denom: float
    cherry_payout: int = 2


MODEL_SPECS = (
    ModelSpec("マイジャグラー", "マイジャグラーV", 240, 96, (5.910, 5.870, 5.830, 5.800, 5.760, 5.670), 34.657, 1024.0, 1024.0),
    ModelSpec("ネオアイム", "ネオアイムジャグラーEX", 252, 96, (6.024, 6.020, 6.016, 6.012, 6.008, 5.848), 35.617, 1092.267, 1092.267),
    ModelSpec("アイムジャグラー", "アイムジャグラーEX", 252, 96, (6.024, 6.020, 6.016, 6.012, 6.008, 5.848), 35.617, 1092.267, 1092.267),
    ModelSpec("ゴーゴージャグラー", "ゴーゴージャグラー3", 240, 96, (6.2499, 6.2002, 6.1502, 6.0698, 5.9998, 5.9201), 33.20, 1092.267, 1092.267),
    ModelSpec("ファンキー", "ファンキージャグラー2", 240, 96, (5.94, 5.9298, 5.8798, 5.8301, 5.8000, 5.7700), 35.62, 1092.27, 1092.27),
    ModelSpec("ハッピー", "ハッピージャグラーVIII", 240, 96, (6.04, 6.01, 5.98, 5.86, 5.84, 5.82), 56.55, 655.36, 655.36, 4),
    ModelSpec("ジャグラーガールズ", "ジャグラーガールズSS", 252, 96, (6.01, 6.01, 6.01, 6.01, 5.92, 5.89), 33.301, 1092.267, 1092.267),
    ModelSpec("ミスタージャグラー", "ミスタージャグラー", 240, 96, (6.24212, 6.18381, 6.13690, 6.09807, 6.05973, 6.01689), 37.236, 655.36, 2173.04),
    ModelSpec("ウルトラミラクル", "ウルトラミラクルジャグラー", 240, 96, (5.940, 5.938, 5.936, 5.934, 5.933, 5.929), 34.86, 1024.0, 1024.0),
)


class TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._in_cell = False
        self._rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] = []
        self._links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "table":
            self._in_table = True
            self._rows = []
        elif self._in_table and tag == "tr":
            self._row = []
        elif self._in_table and tag in {"td", "th"}:
            self._in_cell = True
            self._cell = []
            self._links = []
        elif self._in_cell and tag == "a" and attrs_dict.get("href"):
            self._links.append(attrs_dict["href"] or "")

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_table and tag in {"td", "th"} and self._in_cell:
            text = " ".join("".join(self._cell).split())
            if self._links:
                text = f"{text}|||{self._links[0]}"
            if self._row is not None:
                self._row.append(text)
            self._in_cell = False
        elif self._in_table and tag == "tr":
            if self._row:
                self._rows.append(self._row)
            self._row = None
        elif tag == "table" and self._in_table:
            self.tables.append(self._rows)
            self._in_table = False


class MinRepoClient:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds
        self.opener = build_opener()
        self.cookies: dict[str, str] = {}
        self.last_fetch = 0.0
        self.browser_path: str | None = None
        self.browser_profile: tempfile.TemporaryDirectory[str] | None = None
        self.browser_profile_ready = False
        self.browser_report_mode = False

    def fetch(self, url: str) -> str:
        if self.browser_report_mode and self._is_report_url(url):
            return self._browser_fetch(url)
        body = self._request(Request(url, headers=self._headers()))
        added_auth_cookie = False
        for name, value in re.findall(r"\$\.cookie\('(_d2|_d_a2)',\s*'([^']+)'", body):
            if name not in self.cookies:
                added_auth_cookie = True
            self.cookies[name] = value
        if self._is_report_url(url) and added_auth_cookie:
            body = self._request(Request(url, headers=self._headers()))
            for name, value in re.findall(r"\$\.cookie\('(_d2|_d_a2)',\s*'([^']+)'", body):
                self.cookies[name] = value
        if self._is_report_url(url) and self._is_browser_challenge(body):
            self.browser_report_mode = True
            return self._browser_fetch(url)
        return body

    @staticmethod
    def _is_report_url(url: str) -> bool:
        first_path = urlparse(url).path.strip("/").split("/", 1)[0]
        return first_path.isdigit()

    @staticmethod
    def _is_browser_challenge(body: str) -> bool:
        if not body.strip() or "action=w_scd_n&_ajax_nonce=" in body:
            return True
        visible = re.sub(r"<[^>]+>", "", body).strip()
        return not visible

    def _browser_fetch(self, url: str) -> str:
        if self.browser_path is None:
            self.browser_path = self._find_browser()
        if self.browser_profile is None:
            self.browser_profile = tempfile.TemporaryDirectory(prefix="minrepo-browser-")

        landing_url = url.split("?", 1)[0]
        if not self.browser_profile_ready:
            landing_body = ""
            for _attempt in range(3):
                landing_body = self._run_browser(landing_url)
                if not self._is_browser_challenge(landing_body):
                    break
            if self._is_browser_challenge(landing_body):
                raise RuntimeError(f"Browser authentication failed after 3 attempts: {landing_url}")
            self.browser_profile_ready = True
            if url == landing_url:
                return landing_body

        last_returncode = 0
        last_stderr = ""
        for _attempt in range(3):
            body, last_returncode, last_stderr = self._run_browser_result(url)
            if last_returncode == 0 and not self._is_browser_challenge(body):
                return body
        detail = " ".join(last_stderr[-500:].split())
        raise RuntimeError(f"Browser fetch returned no report: {url} / exit={last_returncode} / {detail}")

    def _run_browser(self, url: str) -> str:
        body, returncode, stderr = self._run_browser_result(url)
        if returncode != 0:
            detail = " ".join(stderr[-500:].split())
            raise RuntimeError(f"Browser fetch failed: {url} / exit={returncode} / {detail}")
        return body

    def _run_browser_result(self, url: str) -> tuple[str, int, str]:
        assert self.browser_path is not None
        assert self.browser_profile is not None

        self._wait_for_delay()
        command = [
            self.browser_path,
            "--headless=new",
            "--disable-gpu",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=390,844",
            f"--user-data-dir={self.browser_profile.name}",
            f"--user-agent={BROWSER_UA}",
            "--virtual-time-budget=15000",
            "--dump-dom",
            url,
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Browser fetch failed: {url}: {exc}") from exc
        finally:
            self.last_fetch = time.monotonic()
        return completed.stdout, completed.returncode, completed.stderr

    @staticmethod
    def _find_browser() -> str:
        candidates = [
            os.environ.get("MINREPO_BROWSER"),
            shutil.which("google-chrome"),
            shutil.which("google-chrome-stable"),
            shutil.which("chrome"),
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
            shutil.which("msedge"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return str(candidate)
        raise RuntimeError("Chrome/Chromiumが見つからないため、みんレポのブラウザ認証を実行できません")

    def _wait_for_delay(self) -> None:
        elapsed = time.monotonic() - self.last_fetch
        if self.last_fetch and elapsed < self.delay_seconds:
            time.sleep(self.delay_seconds - elapsed)

    def _request(self, req: Request) -> str:
        retryable_statuses = {429, 500, 502, 503, 504}
        for attempt in range(3):
            self._wait_for_delay()
            try:
                with self.opener.open(req, timeout=30) as res:
                    return res.read().decode("utf-8", errors="replace")
            except HTTPError as exc:
                if exc.code not in retryable_statuses or attempt == 2:
                    raise RuntimeError(f"HTTP {exc.code}: {req.full_url}") from exc
                print(
                    f"HTTP {exc.code} のため再試行します "
                    f"({attempt + 1}/2): {req.full_url}"
                )
            except URLError as exc:
                if attempt == 2:
                    raise RuntimeError(f"Fetch failed: {req.full_url}: {exc}") from exc
                print(f"通信エラーのため再試行します ({attempt + 1}/2): {req.full_url}")
            finally:
                self.last_fetch = time.monotonic()
        raise RuntimeError(f"Fetch failed after retries: {req.full_url}")

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
        }
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
        return headers


def parse_tables(source: str) -> list[list[list[str]]]:
    parser = TableParser()
    parser.feed(source)
    return parser.tables


def split_link(cell: str) -> tuple[str, str | None]:
    if "|||" in cell:
        text, link = cell.split("|||", 1)
        return text.strip(), link.strip()
    return cell.strip(), None


def parse_int(value: Any) -> int | None:
    if value is None:
        return None
    # Linked cells use "display|||url"; an absent display must never yield
    # a numeric report ID or unit number from the address.
    text = html.unescape(split_link(str(value))[0]).strip()
    if not text or text == "-":
        return None
    negative = False
    if any(mark in text for mark in ("▲", "△", "マイナス")):
        negative = True
    text = text.replace("−", "-").replace("－", "-").replace("▲", "").replace("△", "").replace("，", ",")
    text = re.sub(r"-\s+(?=\d)", "-", text)
    text = text.replace("+", "").replace(",", "").replace("枚", "").replace("G", "").replace("マイナス", "")
    m = re.search(r"-?\d+", text)
    if not m:
        return None
    number = int(m.group(0))
    if negative and number > 0:
        number *= -1
    return number


def parse_percent(value: Any) -> float | None:
    if value is None:
        return None
    text = split_link(str(value))[0]
    m = re.search(r"-?\d+(?:\.\d+)?", text.replace("−", "-").replace("－", "-"))
    return float(m.group(0)) if m else None


def parse_rate(value: Any) -> float | None:
    if value is None:
        return None
    text = split_link(str(value))[0]
    if "/" in text:
        text = text.split("/", 1)[1]
    m = re.search(r"\d+(?:\.\d+)?", text.replace(",", ""))
    return float(m.group(0)) if m else None


def report_date_from_text(text: str, today: date) -> date | None:
    m = re.search(r"(\d{1,2})/(\d{1,2})\((.)\)", text)
    if not m:
        return None
    month, day, weekday = int(m.group(1)), int(m.group(2)), m.group(3)
    for year in range(today.year + 1, today.year - 4, -1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate > today:
            continue
        if weekday in WEEKDAY_INDEX and candidate.weekday() != WEEKDAY_INDEX[weekday]:
            continue
        return candidate
    return None


def find_latest_report(source: str, tag_url: str, today: date) -> dict[str, Any]:
    tables = parse_tables(source)
    for table in tables:
        if not table:
            continue
        header = [split_link(c)[0] for c in table[0]]
        if len(header) >= 2 and header[0] == "日付" and "総差枚" in header[1]:
            for row in table[1:]:
                if not row or row[0] == "日付":
                    continue
                date_text, href = split_link(row[0])
                rep_date = report_date_from_text(date_text, today)
                if rep_date and href:
                    report_url = urljoin(tag_url, href)
                    report_id = urlparse(report_url).path.strip("/").split("/")[0]
                    return {"date": rep_date, "url": report_url, "id": report_id, "label": date_text}
    raise RuntimeError("最新掲載日の行が見つかりませんでした")


def is_juggler(machine: str) -> bool:
    return "ジャグラー" in machine or "アイム" in machine


def spec_for(machine: str) -> ModelSpec:
    for spec in MODEL_SPECS:
        if spec.key in machine:
            return spec
    return MODEL_SPECS[1]


def header_map(header: list[str]) -> dict[str, int]:
    return {split_link(name)[0]: i for i, name in enumerate(header)}


def parse_all_units(source: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for table in parse_tables(source):
        if not table:
            continue
        header = [split_link(c)[0] for c in table[0]]
        if {"機種", "台番", "差枚", "G数"}.issubset(set(header)):
            h = header_map(header)
            for row in table[1:]:
                if len(row) <= max(h["機種"], h["台番"]) or split_link(row[0])[0] in {"機種", "平均"}:
                    continue
                # Keep identifiable short rows so an absent trailing G count
                # is retried instead of silently dropping the unit.
                if len(row) < len(header):
                    row = row + [""] * (len(header) - len(row))
                machine = split_link(row[h["機種"]])[0]
                if not is_juggler(machine):
                    continue
                unit = parse_int(split_link(row[h["台番"]])[0])
                if unit is None:
                    continue
                rows.append(
                    {
                        "machine": machine,
                        "unit": unit,
                        "diff": parse_int(row[h["差枚"]]),
                        "games": parse_int(row[h["G数"]]),
                        "payout_rate": parse_percent(row[h["出率"]]) if "出率" in h else None,
                        "bb": parse_int(row[h["BB"]]) if "BB" in h else None,
                        "rb": parse_int(row[h["RB"]]) if "RB" in h else None,
                        "combined_rate": parse_rate(row[h["合成"]]) if "合成" in h else None,
                        "bb_rate": parse_rate(row[h["BB率"]]) if "BB率" in h else None,
                        "rb_rate": parse_rate(row[h["RB率"]]) if "RB率" in h else None,
                        "source": "all",
                    }
                )
    return rows


def parse_graph_units(source: str) -> dict[int, dict[str, int | None]]:
    """Read per-unit diff/G values from the machine page's graph list."""
    match = re.search(
        r'<ul\b[^>]*class=["\'][^"\']*\bslump_list\b[^"\']*["\'][^>]*>(.*?)</ul\s*>',
        source,
        re.I | re.S,
    )
    if not match:
        return {}

    rows: dict[int, dict[str, int | None]] = {}
    for item in re.findall(r"<li\b[^>]*>(.*?)</li\s*>", match.group(1), re.I | re.S):
        unit_match = re.search(r'href=["\'][^"\']*[?&]num=(\d+)[^"\']*["\']', item, re.I)
        if not unit_match:
            continue
        unit = int(unit_match.group(1))
        for table in parse_tables(item):
            if len(table) < 2:
                continue
            header = [split_link(cell)[0] for cell in table[0]]
            if not {"差枚", "G数"}.issubset(set(header)):
                continue
            h = header_map(header)
            values = table[1]
            if len(values) < len(header):
                continue
            rows[unit] = {
                "diff": parse_int(values[h["差枚"]]),
                "games": parse_int(values[h["G数"]]),
            }
            break
    return rows


def parse_machine_units(source: str, machine: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    graph_rows = parse_graph_units(source)
    for table in parse_tables(source):
        if not table:
            continue
        header = [split_link(c)[0] for c in table[0]]
        required = {"台番", "差枚", "G数", "BB", "RB"}
        if not required.issubset(set(header)):
            continue
        h = header_map(header)
        for row in table[1:]:
            if len(row) <= h["台番"] or split_link(row[0])[0] in {"台番", "平均"}:
                continue
            if len(row) < len(header):
                row = row + [""] * (len(header) - len(row))
            unit = parse_int(split_link(row[h["台番"]])[0])
            if unit is None:
                continue
            graph_row = graph_rows.get(unit, {})
            diff = parse_int(row[h["差枚"]])
            games = parse_int(row[h["G数"]])
            if any(value is not None and graph_row.get(key) not in (None, value)
                   for key, value in (("games", games), ("diff", diff))):
                graph_row = {}
            selected_diff = diff if diff is not None else graph_row.get("diff")
            selected_games = games if games is not None else graph_row.get("games")
            payout_rate = parse_percent(row[h["出率"]]) if "出率" in h else None
            if (
                payout_rate is None
                and isinstance(selected_diff, int)
                and isinstance(selected_games, int)
                and selected_games > 0
            ):
                payout_rate = 100 + selected_diff / (selected_games * 3) * 100
            rows.append(
                {
                    "machine": machine,
                    "unit": unit,
                    "diff": selected_diff,
                    "games": selected_games,
                    "payout_rate": payout_rate,
                    "bb": parse_int(row[h["BB"]]),
                    "rb": parse_int(row[h["RB"]]),
                    "combined_rate": parse_rate(row[h["合成"]]) if "合成" in h else None,
                    "bb_rate": parse_rate(row[h["BB率"]]) if "BB率" in h else None,
                    "rb_rate": parse_rate(row[h["RB率"]]) if "RB率" in h else None,
                    "source": "machine",
                }
            )
    return rows


def _needs_summary(row: dict[str, Any]) -> bool:
    """Only a confirmed 0G unit can omit its net medal count."""
    games = row.get("games")
    return not isinstance(games, int) or games < 0 or (games > 0 and not isinstance(row.get("diff"), int))


def missing_diff_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if _needs_summary(row)]


def missing_grape_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unlike daily summaries, the latest estimates require bonus totals."""
    return [
        row for row in rows
        if _needs_summary(row) or (row["games"] > 0 and any(not isinstance(row.get(k), int) for k in ("bb", "rb")))
    ]


def parse_individual_unit(source: str, machine: str, unit: int) -> dict[str, Any] | None:
    result: dict[str, Any] = {"machine": machine, "unit": unit, "source": "unit"}
    found = False
    for table in parse_tables(source):
        if len(table) < 2:
            continue
        h = header_map(table[0])
        values = table[1]
        if len(values) < len(table[0]):
            values = values + [""] * (len(table[0]) - len(values))
        if "台番" in h and parse_int(values[h["台番"]]) != unit:
            continue
        if "機種" in h and split_link(values[h["機種"]])[0] not in ("", machine):
            continue
        if {"機種", "差枚", "G数"}.issubset(h):
            result.update(diff=parse_int(values[h["差枚"]]), games=parse_int(values[h["G数"]]),
                          payout_rate=parse_percent(values[h["出率"]]) if "出率" in h else None)
            found = True
        if {"BB", "RB"}.issubset(h):
            result.update(bb=parse_int(values[h["BB"]]), rb=parse_int(values[h["RB"]]))
            for label, key in (("合成", "combined_rate"), ("BB率", "bb_rate"), ("RB率", "rb_rate")):
                result[key] = parse_rate(values[h[label]]) if label in h else None
    return result if found else None


def merge_missing(row: dict[str, Any], fetched: dict[str, Any]) -> None:
    """Only join compatible measurements; a reported zero is never a gap."""
    if (row["machine"], row["unit"]) != (fetched["machine"], fetched["unit"]):
        return
    if any(row.get(k) is not None and fetched.get(k) not in (None, row[k])
           for k in ("diff", "games", "bb", "rb")):
        return
    row.update({k: value for k, value in fetched.items() if value is not None and row.get(k) is None})


def fill_missing_diffs(client: MinRepoClient, latest: dict[str, Any],
                       rows: list[dict[str, Any]], *, machine_pages: bool = True) -> None:
    """Recover exact signed values, never infer them from rounded payout rates."""
    by_key = {(row["machine"], row["unit"]): row for row in rows}
    if machine_pages:
        for machine in sorted({row["machine"] for row in missing_diff_rows(rows)}):
            try:
                source = client.fetch(f"{BASE_URL}/{latest['id']}/?kishu={quote(machine)}")
            except RuntimeError:
                continue
            for fetched in parse_machine_units(source, machine):
                row = by_key.get((machine, fetched["unit"]))
                if row is not None:
                    merge_missing(row, fetched)
    for row in missing_diff_rows(rows):
        try:
            source = client.fetch(f"{BASE_URL}/{latest['id']}/?num={row['unit']}")
        except RuntimeError:
            continue
        fetched = parse_individual_unit(source, row["machine"], row["unit"])
        if fetched:
            merge_missing(row, fetched)


def require_complete_diffs(rows: list[dict[str, Any]], context: str) -> None:
    missing = missing_diff_rows(rows)
    if not rows or missing:
        sample = ", ".join(str(row["unit"]) for row in missing[:8])
        raise RuntimeError(f"差枚/G数が未取得のため保存を保留: {context} / rows={len(rows)} missing={len(missing)} units={sample}")


def estimate_grape(row: dict[str, Any]) -> dict[str, Any]:
    games, diff, bb, rb = row.get("games"), row.get("diff"), row.get("bb"), row.get("rb")
    if not all(isinstance(x, int) for x in (games, diff, bb, rb)) or games <= 0:
        return {"grape_denom": None, "grade": "計算不可"}

    spec = spec_for(row["machine"])
    replay_count = games / REPLAY_DENOM
    known_payout = bb * spec.big_payout + rb * spec.reg_payout
    known_payout += games / spec.cherry_denom * spec.cherry_payout
    known_payout += games / spec.bell_denom * 14
    known_payout += games / spec.pierrot_denom * 10
    input_medals = (games - replay_count) * 3
    grape_count = (diff + input_medals - known_payout) / 8
    if grape_count <= 0:
        return {"grape_denom": None, "grade": "計算不可"}
    denom = games / grape_count
    return {"grape_denom": denom, "grade": grade_grape(denom, spec), "model": spec.display}


def grade_grape(denom: float, spec: ModelSpec) -> str:
    pairs = [(1, spec.grape_denoms[0]), (2, spec.grape_denoms[1]), (3, spec.grape_denoms[2]), (4, spec.grape_denoms[3]), (5, spec.grape_denoms[4]), (6, spec.grape_denoms[5])]
    nearest_setting, nearest_denom = min(pairs, key=lambda item: abs(denom - item[1]))
    if denom <= spec.grape_denoms[5]:
        return f"設定6以上目安"
    if denom > spec.grape_denoms[0]:
        return f"設定1未満目安"
    return f"設定{nearest_setting}近辺"


def fmt_int(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) else "-"


def fmt_grape(value: Any) -> str:
    return f"1/{value:.2f}" if isinstance(value, (int, float)) and math.isfinite(value) else "-"


def fmt_rate(value: Any) -> str:
    return f"1/{value:.0f}" if isinstance(value, (int, float)) and math.isfinite(value) else "-"


def collect_hall(client: MinRepoClient, hall: dict[str, str], today: date) -> dict[str, Any]:
    tag_html = client.fetch(hall["tag_url"])
    latest = find_latest_report(tag_html, hall["tag_url"], today)
    all_url = f"{latest['url'].rstrip('/')}/?kishu=all&sort=num"
    all_rows = parse_all_units(client.fetch(all_url))

    by_key: dict[tuple[str, int], dict[str, Any]] = {(r["machine"], r["unit"]): r for r in all_rows}
    machines = sorted({r["machine"] for r in all_rows})
    for machine in machines:
        machine_url = f"{BASE_URL}/{latest['id']}/?kishu={quote(machine)}"
        for row in parse_machine_units(client.fetch(machine_url), machine):
            key = (row["machine"], row["unit"])
            merged = by_key.get(key, {"machine": row["machine"], "unit": row["unit"]})
            merge_missing(merged, row)
            by_key[key] = merged

    values = list(by_key.values())
    fill_missing_diffs(client, latest, values, machine_pages=False)
    require_complete_diffs(values, all_url)
    if missing_grape_rows(values):
        raise RuntimeError(f"BB/RBが未取得のため保存を保留: {all_url}")
    rows = []
    for row in by_key.values():
        row.update(estimate_grape(row))
        rows.append(row)
    rows.sort(key=lambda r: (r["machine"], r["unit"]))
    return {"hall": hall["name"], "latest": latest, "rows": rows}


def summarize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for machine in sorted({r["machine"] for r in rows}):
        ms = [r for r in rows if r["machine"] == machine]
        calc = [r for r in ms if isinstance(r.get("grape_denom"), (int, float))]
        total_games = sum((r.get("games") or 0) for r in ms)
        total_bb = sum((r.get("bb") or 0) for r in ms)
        total_rb = sum((r.get("rb") or 0) for r in ms)
        result.append(
            {
                "machine": machine,
                "count": len(ms),
                "calc_count": len(calc),
                "avg_grape": sum(r["grape_denom"] for r in calc) / len(calc) if calc else None,
                "avg_games": round(total_games / len(ms)) if ms else None,
                "total_diff": sum((r.get("diff") or 0) for r in ms),
                "bb": total_bb,
                "rb": total_rb,
                "combined_rate": total_games / (total_bb + total_rb) if total_bb + total_rb > 0 else None,
                "bb_rate": total_games / total_bb if total_bb > 0 else None,
                "rb_rate": total_games / total_rb if total_rb > 0 else None,
            }
        )
    return result


def write_outputs(results: list[dict[str, Any]]) -> None:
    Path("reports").mkdir(exist_ok=True)
    Path("exports").mkdir(exist_ok=True)

    lines: list[str] = []
    lines.append("# 最新掲載日 ジャグラーぶどう逆算")
    lines.append("")
    lines.append(f"生成日時: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}")
    lines.append("")
    lines.append("前提: 最新掲載日のジャグラー各機種だけを対象に、BB/RB・差枚・G数から台番別に逆算しています。チェリー、ベル、ピエロは実測値ではなく機種別の公表確率前提です。")
    lines.append("")

    csv_rows: list[dict[str, Any]] = []
    for result in results:
        latest = result["latest"]
        rows = result["rows"]
        lines.append(f"## {result['hall']}")
        lines.append("")
        lines.append(f"- 参照データ日: {latest['date'].isoformat()} ({latest['label']})")
        lines.append(f"- レポートURL: {latest['url']}")
        lines.append(f"- 対象台数: {len(rows)}")
        lines.append("")
        lines.append("### 機種別まとめ")
        lines.append("")
        lines.append("| 機種 | 推定ぶどう | 合算確率 | BIG確率 | REG確率 | 台数 | 計算台数 | 平均G | 合計差枚 | BB/RB |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for s in summarize(rows):
            lines.append(
                f"| {s['machine']} | {fmt_grape(s['avg_grape'])} | {fmt_rate(s['combined_rate'])} | {fmt_rate(s['bb_rate'])} | {fmt_rate(s['rb_rate'])} | {s['count']} | {s['calc_count']} | {fmt_int(s['avg_games'])} | {fmt_int(s['total_diff'])} | {fmt_int(s['bb'])}/{fmt_int(s['rb'])} |"
            )
        lines.append("")
        lines.append("### 台番別")
        lines.append("")
        for machine in sorted({r["machine"] for r in rows}):
            ms = sorted([r for r in rows if r["machine"] == machine], key=lambda r: r["unit"])
            lines.append(f"#### {machine}")
            lines.append("")
            lines.append("| 台番 | 推定ぶどう | 判定 | G数 | 差枚 | BB/RB | 出率 |")
            lines.append("|---:|---:|---|---:|---:|---:|---:|")
            for r in ms:
                rate = f"{r['payout_rate']:.1f}%" if isinstance(r.get("payout_rate"), (int, float)) else "-"
                lines.append(
                    f"| {r['unit']} | {fmt_grape(r.get('grape_denom'))} | {r.get('grade', '-')} | {fmt_int(r.get('games'))} | {fmt_int(r.get('diff'))} | {fmt_int(r.get('bb'))}/{fmt_int(r.get('rb'))} | {rate} |"
                )
                csv_rows.append(
                    {
                        "hall": result["hall"],
                        "date": latest["date"].isoformat(),
                        "machine": machine,
                        "unit": r["unit"],
                        "grape_denom": f"{r.get('grape_denom'):.4f}" if isinstance(r.get("grape_denom"), (int, float)) else "",
                        "grade": r.get("grade", ""),
                        "games": r.get("games", ""),
                        "diff": r.get("diff", ""),
                        "bb": r.get("bb", ""),
                        "rb": r.get("rb", ""),
                        "payout_rate": r.get("payout_rate", ""),
                    }
                )
            lines.append("")

    Path("reports/grape_estimates.md").write_text("\n".join(lines), encoding="utf-8")
    with Path("exports/latest_grapes.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(csv_rows[0].keys()) if csv_rows else ["hall"])
        writer.writeheader()
        writer.writerows(csv_rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--delay", type=float, default=None)
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    delay = args.delay if args.delay is not None else float(config.get("delay_seconds", 10))
    client = MinRepoClient(delay_seconds=delay)
    today = datetime.now(JST).date()

    results = [collect_hall(client, hall, today) for hall in config["halls"]]
    write_outputs(results)


if __name__ == "__main__":
    main()
