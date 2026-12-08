"""ClickHouse client for querying 649.5B-row wiki.wikistat with true server-side timing & SQLite caching."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_CLICKHOUSE_URL = "https://sql-clickhouse.clickhouse.com"
DEFAULT_CLICKHOUSE_USER = "demo"
DEFAULT_CLICKHOUSE_DATABASE = "default"
DATASET_ROWS_NOTE = "wiki.wikistat · 649.5B rows · primary key (path, time)"

def load_env_files(base_dir: Path | None = None) -> None:
    """Load .env from data-detective/ or its parent berlin_hackathon/ directory."""
    here = base_dir or Path(__file__).resolve().parent
    for candidate in (here / ".env", here.parent / ".env"):
        if not candidate.exists():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v


def escape_sql_str(value: str) -> str:
    """Escape a string literal safely for ClickHouse single-quoted SQL."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", str(value))
    return cleaned.replace("\\", "\\\\").replace("'", "\\'")


def normalize_wiki_path(topic: str) -> str:
    """Convert a human Wikipedia topic into a clean wiki.wikistat path."""
    cleaned = re.sub(r"\s+", " ", (topic or "").strip())
    if not cleaned:
        return ""
    cleaned = cleaned.replace(" ", "_").strip("/")
    if "/wiki/" in cleaned:
        cleaned = cleaned.split("/wiki/", 1)[-1]
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def peak_window_bounds(peak_date: str, days_before: int = 1, days_after: int = 2) -> tuple[str, str]:
    """Compute a tight 3-day [start, end) window around peak_date for ultra-fast ClickHouse scans."""
    dt = date.fromisoformat(str(peak_date)[:10])
    start = (dt - timedelta(days=days_before)).isoformat()
    end = (dt + timedelta(days=days_after)).isoformat()
    return start, end


def compute_spike_metrics(series: list[dict[str, Any]], window_days: int = 12) -> dict[str, Any]:
    """Compute baseline median, peak date, peak views, spike multiplier, and tight window."""
    if not series:
        return {
            "median_views": 0,
            "peak_day": None,
            "peak_views": 0,
            "spike_multiplier": 1.0,
            "spike_pct": 0,
            "total_views": 0,
            "window_series": [],
        }

    normalized = []
    for row in series:
        day_str = str(row.get("day", ""))[:10]
        try:
            views = int(float(row.get("views", 0)))
        except (TypeError, ValueError):
            views = 0
        if day_str:
            normalized.append({"day": day_str, "views": views})

    normalized.sort(key=lambda r: r["day"])
    if not normalized:
        return {
            "median_views": 0,
            "peak_day": None,
            "peak_views": 0,
            "spike_multiplier": 1.0,
            "spike_pct": 0,
            "total_views": 0,
            "window_series": [],
        }

    view_values = [r["views"] for r in normalized]
    positive_values = [v for v in view_values if v > 0]
    median_val = float(statistics.median(positive_values or view_values))
    peak_row = max(normalized, key=lambda r: r["views"])
    peak_views = peak_row["views"]
    peak_day = peak_row["day"]

    denom = max(median_val, 1.0)
    multiplier = round(peak_views / denom, 2)
    spike_pct = int(round((multiplier - 1.0) * 100.0))

    window_series = normalized
    try:
        peak_dt = date.fromisoformat(peak_day)
        lo = (peak_dt - timedelta(days=window_days)).isoformat()
        hi = (peak_dt + timedelta(days=window_days)).isoformat()
        sliced = [r for r in normalized if lo <= r["day"] <= hi]
        if len(sliced) >= 5:
            window_series = sliced
    except ValueError:
        pass

    return {
        "median_views": int(round(median_val)),
        "peak_day": peak_day,
        "peak_views": peak_views,
        "spike_multiplier": multiplier,
        "spike_pct": max(spike_pct, 0),
        "total_views": sum(view_values),
        "window_series": window_series,
    }


class ClickHouseClient:
    def __init__(self, db_path: Path, base_dir: Path | None = None) -> None:
        load_env_files(base_dir)
        self.db_path = Path(db_path)
        self.url = os.environ.get("CLICKHOUSE_URL", "").strip() or DEFAULT_CLICKHOUSE_URL
        self.user = os.environ.get("CLICKHOUSE_USER", "").strip() or DEFAULT_CLICKHOUSE_USER
        self.password = os.environ.get("CLICKHOUSE_PASSWORD", "").strip()
        self.database = os.environ.get("CLICKHOUSE_DATABASE", "").strip() or DEFAULT_CLICKHOUSE_DATABASE
        self._init_db()

    @contextlib.contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ch_cache (
                    cache_key TEXT PRIMARY KEY,
                    sql TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    elapsed_ms REAL NOT NULL,
                    server_ms REAL NOT NULL DEFAULT 0.0,
                    rows_read INTEGER NOT NULL DEFAULT 0,
                    rows_note TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Safe migration for existing cache.db created before server_ms/rows_read columns
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(ch_cache)").fetchall()}
            if "server_ms" not in cols:
                conn.execute("ALTER TABLE ch_cache ADD COLUMN server_ms REAL NOT NULL DEFAULT 0.0")
            if "rows_read" not in cols:
                conn.execute("ALTER TABLE ch_cache ADD COLUMN rows_read INTEGER NOT NULL DEFAULT 0")

    def _cache_key(self, sql: str) -> str:
        norm = " ".join(sql.split())
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]

    def get_cached(self, sql: str) -> dict[str, Any] | None:
        key = self._cache_key(sql)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM ch_cache WHERE cache_key = ?", (key,)).fetchone()
        if not row:
            return None
        server_ms = float(row["server_ms"] or 0.0)
        wall_ms = float(row["elapsed_ms"] or 0.0)
        return {
            "data": json.loads(row["data_json"]),
            "sql": row["sql"],
            "elapsed_ms": server_ms if server_ms > 0 else wall_ms,
            "server_ms": server_ms,
            "wall_ms": wall_ms,
            "rows_read": int(row["rows_read"] or 0),
            "rows_note": row["rows_note"],
            "source": "cache",
            "cached_at": row["created_at"],
        }

    def put_cached(
        self,
        sql: str,
        data: list[dict[str, Any]],
        elapsed_ms: float,
        rows_note: str = DATASET_ROWS_NOTE,
        *,
        server_ms: float = 0.0,
        rows_read: int = 0,
    ) -> None:
        key = self._cache_key(sql)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ch_cache
                (cache_key, sql, data_json, elapsed_ms, server_ms, rows_read, rows_note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    sql.strip(),
                    json.dumps(data),
                    round(elapsed_ms, 1),
                    round(server_ms, 1),
                    int(rows_read),
                    rows_note,
                    now,
                ),
            )

    def execute_query(
        self,
        sql: str,
        *,
        allow_live: bool = True,
        force_refresh: bool = False,
        fallback_data: list[dict[str, Any]] | None = None,
        timeout: int = 45,
    ) -> dict[str, Any]:
        clean_sql = sql.strip()
        if not force_refresh:
            cached = self.get_cached(clean_sql)
            if cached is not None:
                return cached

        if not allow_live:
            return {
                "data": list(fallback_data or []),
                "sql": clean_sql,
                "elapsed_ms": 0.0,
                "server_ms": 0.0,
                "wall_ms": 0.0,
                "rows_read": 0,
                "rows_note": f"{DATASET_ROWS_NOTE} (local snapshot)",
                "source": "snapshot",
            }

        params = urllib.parse.urlencode({"database": self.database, "default_format": "JSON"})
        full_url = f"{self.url.rstrip('/')}/?{params}"
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if self.user:
            token = base64.b64encode(f"{self.user}:{self.password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"

        req = urllib.request.Request(full_url, data=clean_sql.encode("utf-8"), headers=headers, method="POST")
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            wall_ms = round((time.monotonic() - t0) * 1000.0, 1)
            stats = body.get("statistics") or {}
            server_ms = round(float(stats.get("elapsed", 0.0)) * 1000.0, 1)
            rows_read = int(stats.get("rows_read", 0) or 0)
            note = DATASET_ROWS_NOTE
            if rows_read:
                note = f"{DATASET_ROWS_NOTE} · scanned {rows_read:,} rows in {server_ms} ms"

            raw_rows = body.get("data", [])
            rows = []
            for r in raw_rows:
                item = dict(r)
                if "views" in item:
                    try:
                        item["views"] = int(item["views"])
                    except (TypeError, ValueError):
                        pass
                rows.append(item)

            self.put_cached(
                clean_sql,
                rows,
                wall_ms,
                note,
                server_ms=server_ms,
                rows_read=rows_read,
            )
            return {
                "data": rows,
                "sql": clean_sql,
                "elapsed_ms": server_ms if server_ms > 0 else wall_ms,
                "server_ms": server_ms,
                "wall_ms": wall_ms,
                "rows_read": rows_read,
                "rows_note": note,
                "source": "live",
            }
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            if fallback_data is not None:
                return {
                    "data": list(fallback_data),
                    "sql": clean_sql,
                    "elapsed_ms": 0.0,
                    "server_ms": 0.0,
                    "wall_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "rows_read": 0,
                    "rows_note": f"{DATASET_ROWS_NOTE} (fallback snapshot)",
                    "source": "snapshot",
                    "error": str(exc),
                }
            raise RuntimeError(f"ClickHouse query failed: {exc}") from exc

    def build_daily_series_sql(self, path: str, start_date: str, end_date: str, project: str = "en") -> str:
        p = escape_sql_str(path)
        proj = escape_sql_str(project)
        s = escape_sql_str(start_date)
        e = escape_sql_str(end_date)
        return (
            "SELECT toDate(time) AS day, sum(hits) AS views\n"
            "FROM wiki.wikistat\n"
            f"WHERE project = '{proj}'\n"
            f"  AND path = '{p}'\n"
            f"  AND time >= '{s}' AND time < '{e}'\n"
            "GROUP BY day\n"
            "ORDER BY day"
        )

    def get_daily_series(
        self,
        path: str,
        start_date: str,
        end_date: str,
        *,
        project: str = "en",
        allow_live: bool = True,
        force_refresh: bool = False,
        fallback_data: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        sql = self.build_daily_series_sql(path, start_date, end_date, project)
        result = self.execute_query(
            sql,
            allow_live=allow_live,
            force_refresh=force_refresh,
            fallback_data=fallback_data,
        )
        result["metrics"] = compute_spike_metrics(result["data"])
        result["unit"] = f"{project}.wikipedia daily views"
        return result

    def build_language_breakdown_sql(self, paths: list[str], start_date: str, end_date: str) -> str:
        quoted = ", ".join(f"'{escape_sql_str(p)}'" for p in paths if p)
        s = escape_sql_str(start_date)
        e = escape_sql_str(end_date)
        return (
            "SELECT project, sum(hits) AS views\n"
            "FROM wiki.wikistat\n"
            f"WHERE path IN ({quoted})\n"
            f"  AND time >= '{s}' AND time < '{e}'\n"
            "GROUP BY project\n"
            "ORDER BY views DESC\n"
            "LIMIT 8"
        )

    def get_language_breakdown(
        self,
        paths: list[str],
        start_date: str,
        end_date: str,
        *,
        peak_date: str | None = None,
        allow_live: bool = True,
        force_refresh: bool = False,
        fallback_data: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        eff_start, eff_end = start_date, end_date
        window_note = f"{start_date} to {end_date}"
        if peak_date:
            try:
                eff_start, eff_end = peak_window_bounds(peak_date, days_before=1, days_after=2)
                window_note = f"3-day peak window ({eff_start} to {eff_end})"
            except ValueError:
                pass
        sql = self.build_language_breakdown_sql(paths, eff_start, eff_end)
        res = self.execute_query(
            sql,
            allow_live=allow_live,
            force_refresh=force_refresh,
            fallback_data=fallback_data,
        )
        res["unit"] = f"8 Wikipedia editions · {window_note}"
        res["window_start"] = eff_start
        res["window_end"] = eff_end
        return res

    def find_topic_spike(
        self,
        topic: str,
        year: int,
        *,
        project: str = "en",
        allow_live: bool = True,
        force_refresh: bool = False,
        fallback_data: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        path = normalize_wiki_path(topic)
        year_int = max(2016, min(2026, int(year)))
        start_date = f"{year_int}-01-01"
        end_date = f"{year_int + 1}-01-01"
        result = self.get_daily_series(
            path,
            start_date,
            end_date,
            project=project,
            allow_live=allow_live,
            force_refresh=force_refresh,
            fallback_data=fallback_data,
        )
        result["wiki_path"] = path
        result["year"] = year_int
        return result

    def get_cache_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM ch_cache").fetchone()["n"]
        return {
            "cached_queries": int(count),
            "endpoint": self.url,
            "dataset": "wiki.wikistat (649.5B rows)",
        }
