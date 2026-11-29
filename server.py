#!/usr/bin/env python3
"""
Data Detective (Rabbit Hole / Zeitgeist X-Ray) — Pure Python stdlib HTTP server.
Zero-leak server-side Mystery redaction, shuffled opaque choices, itemized case bounties,
Wildcard Anomaly paid progression, ClickHouse (649.5B rows), Tavily, and F13 Espresso.
"""

from __future__ import annotations

import contextlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = BASE_DIR / "cache.db"
DEFAULT_ASSETS_DIR = BASE_DIR / "assets"

from cases import (
    CASES,
    CASES_BY_ID,
    TAVILY_UNLOCK_COST,
    build_shuffled_choices,
    evaluate_guess,
    get_asset_prompt,
    render_fallback_asset_svg,
    render_fallback_bar_chart,
    render_fallback_line_chart,
    render_fallback_xray,
)
from clickhouse_client import ClickHouseClient, compute_spike_metrics, load_env_files, normalize_wiki_path
from espresso_client import (
    SUPPORTED_LANGUAGES,
    EspressoClient,
    build_line_chart_prompt,
)
from svg_processor import process_svg
from tavily_client import TavilyClient

WILDCARD_PLATE_COSTS: dict[str, tuple[str, int]] = {
    "chart": ("Attention Curve", 0),
    "lang_mix": ("Language Mix", 60),
    "xray": ("55-Lang X-Ray", 125),
    "tavily": ("Tavily Dispatch", TAVILY_UNLOCK_COST),
}


def _detective_rank(total_score: int, solved_count: int) -> str:
    if solved_count >= 4 and total_score >= 3000:
        return "Chief Archivist"
    if solved_count >= 3 or total_score >= 2100:
        return "Lead Forensic Analyst"
    if solved_count >= 2 or total_score >= 1300:
        return "Senior Investigator"
    if solved_count >= 1 or total_score >= 500:
        return "Field Detective"
    return "Junior Sleuth"


def redact_sql_for_mystery(sql: str) -> str:
    """Redact Wikipedia article path literals in ClickHouse SQL while a Mystery case is unsolved."""
    if not sql:
        return sql
    redacted = re.sub(
        r"(path\s*=\s*)'[^']*'",
        r"\1'████████████ [SOLVE CASE TO UNLOCK]'",
        sql,
        flags=re.IGNORECASE,
    )
    redacted = re.sub(
        r"(path\s+IN\s*\()[^)]*(\))",
        r"\1'████████ [SOLVE CASE TO UNLOCK]'\2",
        redacted,
        flags=re.IGNORECASE,
    )
    return redacted


class AppState:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH, assets_dir: Path = DEFAULT_ASSETS_DIR) -> None:
        load_env_files(BASE_DIR)
        self.db_path = Path(db_path)
        self.assets_dir = Path(assets_dir)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.ch = ClickHouseClient(self.db_path, base_dir=BASE_DIR)
        self.espresso = EspressoClient(self.db_path, self.assets_dir, base_dir=BASE_DIR)
        self.tavily = TavilyClient(self.db_path, base_dir=BASE_DIR)
        self._daily_cache: dict[str, Any] | None = None
        # Server-side-only secret clue lookup: (case_id, asset_id) -> {clue_id: {text, kind, spoiler}}
        self._secret_clues: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._init_progress_tables()
        self._migrate_legacy_wildcard_assets()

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

    def _init_progress_tables(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS case_progress (
                    case_id TEXT PRIMARY KEY,
                    solved INTEGER NOT NULL DEFAULT 0,
                    score INTEGER NOT NULL DEFAULT 0,
                    best_score INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    revealed_clues_json TEXT NOT NULL DEFAULT '[]',
                    unlocked_assets_json TEXT NOT NULL DEFAULT '["chart"]',
                    tavily_unlocked INTEGER NOT NULL DEFAULT 0,
                    shuffle_seed INTEGER NOT NULL DEFAULT 0,
                    explorer_peeked INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(case_progress)").fetchall()}
            if "unlocked_assets_json" not in cols:
                conn.execute("ALTER TABLE case_progress ADD COLUMN unlocked_assets_json TEXT NOT NULL DEFAULT '[\"chart\"]'")
            if "tavily_unlocked" not in cols:
                conn.execute("ALTER TABLE case_progress ADD COLUMN tavily_unlocked INTEGER NOT NULL DEFAULT 0")
            if "shuffle_seed" not in cols:
                conn.execute("ALTER TABLE case_progress ADD COLUMN shuffle_seed INTEGER NOT NULL DEFAULT 0")
            if "explorer_peeked" not in cols:
                conn.execute("ALTER TABLE case_progress ADD COLUMN explorer_peeked INTEGER NOT NULL DEFAULT 0")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS detective_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS explore_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    wiki_path TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    peak_day TEXT,
                    spike_multiplier REAL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def _get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM detective_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO detective_meta (key, value) VALUES (?, ?)", (key, value))

    def _migrate_legacy_wildcard_assets(self) -> None:
        """
        Migrate any legacy entity-named wildcard assets (e.g. wildcard_xray_aurora_en.png)
        to opaque neutral filenames (wildcard_plate_chart, wildcard_plate_xray_en) so
        DevTools Network URLs never leak the Wildcard subject.
        """
        saved_raw = self._get_meta("wildcard_snapshot")
        if not saved_raw:
            return
        try:
            snap = json.loads(saved_raw)
        except Exception:
            return

        changed = False
        mappings = [
            ("chart_slug", "wildcard_plate_chart"),
            ("xray_slug", "wildcard_plate_xray_en"),
        ]
        for field, target_slug in mappings:
            old_slug = snap.get(field)
            if not old_slug or old_slug == target_slug:
                continue
            with self._connect() as conn:
                old_row = conn.execute("SELECT * FROM espresso_cache WHERE cache_key = ?", (old_slug,)).fetchone()
            if old_row:
                new_svg = f"{target_slug}.svg"
                old_svg_path = self.assets_dir / old_row["svg_file"]
                new_svg_path = self.assets_dir / new_svg
                if old_svg_path.exists() and not new_svg_path.exists():
                    shutil.copy2(old_svg_path, new_svg_path)

                new_png = None
                if old_row["png_file"]:
                    new_png = f"{target_slug}.png"
                    old_png_path = self.assets_dir / old_row["png_file"]
                    new_png_path = self.assets_dir / new_png
                    if old_png_path.exists() and not new_png_path.exists():
                        shutil.copy2(old_png_path, new_png_path)

                if new_svg_path.exists():
                    with self._connect() as conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO espresso_cache
                            (cache_key, kind, prompt, language, photo, svg_file, png_file, latency_ms, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                target_slug,
                                old_row["kind"],
                                old_row["prompt"],
                                old_row["language"],
                                old_row["photo"],
                                new_svg,
                                new_png,
                                old_row["latency_ms"],
                                old_row["created_at"],
                            ),
                        )
                    snap[field] = target_slug
                    changed = True

        if changed:
            self._set_meta("wildcard_snapshot", json.dumps(snap))

    def _get_meta_int(self, key: str, default: int = 0) -> int:
        val = self._get_meta(key)
        if val is None:
            return default
        try:
            return int(val)
        except ValueError:
            return default

    def _set_meta_int(self, key: str, value: int) -> None:
        self._set_meta(key, str(int(value)))

    def _asset_label_and_cost(self, case_id: str, asset_id: str) -> tuple[str, int]:
        if asset_id == "tavily":
            return "Tavily Dispatch", TAVILY_UNLOCK_COST
        if case_id == "case-daily":
            return WILDCARD_PLATE_COSTS.get(asset_id, (asset_id, 0))
        case = CASES_BY_ID.get(case_id)
        if not case:
            return asset_id, 0
        for a in case["assets"]:
            if a["id"] == asset_id:
                return a["tab_label"], int(a.get("unlock_cost", 0))
        return asset_id, 0

    def _compute_score_breakdown(
        self,
        case_id: str,
        revealed_clues: list[dict[str, Any]],
        unlocked_assets: list[str],
        tavily_unlocked: bool,
        wrong_attempts: int,
        explorer_peeked: bool = False,
    ) -> dict[str, Any]:
        """Single source of truth for case score & itemized bounty breakdown."""
        base = 1000
        if explorer_peeked:
            return {
                "base": base,
                "items": [{"label": "Explorer peek used · 0 pts eligible", "delta": -base}],
                "total_deducted": base,
                "floor": 0,
                "floored": False,
                "explorer_peeked": True,
                "final_bounty": 0,
            }

        items: list[dict[str, Any]] = []
        total_deducted = 0

        for aid in unlocked_assets:
            label, cost = self._asset_label_and_cost(case_id, aid)
            if cost > 0:
                items.append({"label": label, "delta": -cost})
                total_deducted += cost

        if tavily_unlocked:
            items.append({"label": "Tavily Dispatch", "delta": -TAVILY_UNLOCK_COST})
            total_deducted += TAVILY_UNLOCK_COST

        clue_cost = sum(50 if c.get("spoiler") else 25 for c in revealed_clues)
        if clue_cost > 0:
            n = len(revealed_clues)
            items.append({"label": f"{n} label reveal{'s' if n != 1 else ''}", "delta": -clue_cost})
            total_deducted += clue_cost

        if wrong_attempts > 0:
            guess_cost = wrong_attempts * 100
            items.append(
                {
                    "label": f"{wrong_attempts} wrong guess{'es' if wrong_attempts != 1 else ''}",
                    "delta": -guess_cost,
                }
            )
            total_deducted += guess_cost

        raw_total = base - total_deducted
        final_bounty = max(150, raw_total)
        return {
            "base": base,
            "items": items,
            "total_deducted": total_deducted,
            "floor": 150,
            "floored": raw_total < 150,
            "explorer_peeked": False,
            "final_bounty": final_bounty,
        }

    def mark_explorer_peeked(self, case_id: str) -> dict[str, Any]:
        """Mark an unsolved case as Explorer-peeked so switching back to Mystery yields 0 pts."""
        prog = self.get_case_progress(case_id)
        if prog["solved"] or prog["explorer_peeked"]:
            return prog
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO case_progress
                (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, explorer_peeked, updated_at)
                VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    explorer_peeked = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    case_id,
                    prog["score"],
                    prog["best_score"],
                    prog["attempts"],
                    json.dumps(prog["revealed_clues"]),
                    json.dumps(prog["unlocked_assets"]),
                    1 if prog["tavily_unlocked"] else 0,
                    prog["shuffle_seed"],
                    now,
                ),
            )
        return self.get_case_progress(case_id)

    def get_case_progress(self, case_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM case_progress WHERE case_id = ?", (case_id,)).fetchone()
        if not row:
            bd = self._compute_score_breakdown(case_id, [], ["chart"], False, 0, False)
            return {
                "case_id": case_id,
                "solved": False,
                "score": 0,
                "best_score": 0,
                "attempts": 0,
                "revealed_clues": [],
                "unlocked_assets": ["chart"],
                "tavily_unlocked": False,
                "shuffle_seed": 0,
                "explorer_peeked": False,
                "potential_score": bd["final_bounty"],
                "score_breakdown": bd,
            }
        revealed = json.loads(row["revealed_clues_json"] or "[]")
        unlocked_assets = json.loads(row["unlocked_assets_json"] or '["chart"]')
        if "chart" not in unlocked_assets:
            unlocked_assets.insert(0, "chart")
        tavily_unlocked = bool(row["tavily_unlocked"])
        attempts = int(row["attempts"])
        explorer_peeked = bool(row["explorer_peeked"])
        bd = self._compute_score_breakdown(case_id, revealed, unlocked_assets, tavily_unlocked, attempts, explorer_peeked)
        return {
            "case_id": case_id,
            "solved": bool(row["solved"]),
            "score": int(row["score"]),
            "best_score": int(row["best_score"]),
            "attempts": attempts,
            "revealed_clues": revealed,
            "unlocked_assets": unlocked_assets,
            "tavily_unlocked": tavily_unlocked,
            "shuffle_seed": int(row["shuffle_seed"] or 0),
            "explorer_peeked": explorer_peeked,
            "potential_score": bd["final_bounty"],
            "score_breakdown": bd,
        }

    def unlock_evidence_plate(self, case_id: str, asset_id: str) -> dict[str, Any]:
        prog = self.get_case_progress(case_id)
        unlocked_assets = list(prog["unlocked_assets"])
        tavily_unlocked = bool(prog["tavily_unlocked"])

        if asset_id == "tavily":
            tavily_unlocked = True
        elif asset_id and asset_id not in unlocked_assets:
            unlocked_assets.append(asset_id)

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO case_progress
                (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    unlocked_assets_json = excluded.unlocked_assets_json,
                    tavily_unlocked = excluded.tavily_unlocked,
                    updated_at = excluded.updated_at
                """,
                (
                    case_id,
                    1 if prog["solved"] else 0,
                    prog["score"],
                    prog["best_score"],
                    prog["attempts"],
                    json.dumps(prog["revealed_clues"]),
                    json.dumps(unlocked_assets),
                    1 if tavily_unlocked else 0,
                    prog["shuffle_seed"],
                    now,
                ),
            )
        return self.get_case_progress(case_id)

    def _lookup_secret_clue(self, case_id: str, asset_id: str, clue_id: str) -> dict[str, Any] | None:
        key = (case_id, asset_id)
        if key not in self._secret_clues:
            # Populate secret clue map on demand if server restarted between requests
            if case_id == "case-daily":
                self.build_daily_case(mode="mystery", allow_live=False)
            elif case_id in CASES_BY_ID:
                self.build_case_dossier(case_id, mode="mystery", allow_live=False)
        return self._secret_clues.get(key, {}).get(clue_id)

    def record_clue_reveal(self, case_id: str, asset_id: str, clue_id: str, spoiler: bool = False) -> dict[str, Any]:
        secret = self._lookup_secret_clue(case_id, asset_id, clue_id)
        eff_spoiler = bool(secret["spoiler"]) if secret else bool(spoiler)
        real_text = secret["text"] if secret else None

        prog = self.get_case_progress(case_id)
        revealed = list(prog["revealed_clues"])
        token = f"{asset_id}:{clue_id}"
        if not any(r.get("token") == token for r in revealed):
            revealed.append({"token": token, "asset_id": asset_id, "clue_id": clue_id, "spoiler": eff_spoiler})
            now = datetime.now(timezone.utc).isoformat()
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO case_progress
                    (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_id) DO UPDATE SET
                        revealed_clues_json = excluded.revealed_clues_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        case_id,
                        1 if prog["solved"] else 0,
                        prog["score"],
                        prog["best_score"],
                        prog["attempts"],
                        json.dumps(revealed),
                        json.dumps(prog["unlocked_assets"]),
                        1 if prog["tavily_unlocked"] else 0,
                        prog["shuffle_seed"],
                        now,
                    ),
                )
        return {
            "ok": True,
            "asset_id": asset_id,
            "clue_id": clue_id,
            "clue_text": real_text,
            "spoiler": eff_spoiler,
            "progress": self.get_case_progress(case_id),
        }

    def submit_guess(self, case_id: str, guess_text: str = "", choice_id: str | None = None) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        prog = self.get_case_progress(case_id)
        public_choices, correct_choice_id = build_shuffled_choices(case_id, case["choices"], prog["shuffle_seed"])
        eval_res = evaluate_guess(
            case,
            guess_text=guess_text,
            choice_id=choice_id,
            correct_choice_id=correct_choice_id,
            public_choices=public_choices,
        )

        now = datetime.now(timezone.utc).isoformat()
        streak = self._get_meta_int("streak", 0)
        best_streak = self._get_meta_int("best_streak", 0)

        if eval_res["correct"]:
            awarded = 0 if prog["explorer_peeked"] else prog["potential_score"]
            new_best = max(prog["best_score"], awarded)
            if not prog["solved"] and not prog["explorer_peeked"]:
                streak += 1
                best_streak = max(best_streak, streak)
                self._set_meta_int("streak", streak)
                self._set_meta_int("best_streak", best_streak)
            all_assets = [a["id"] for a in case["assets"]]
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO case_progress
                    (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                    VALUES (?, 1, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(case_id) DO UPDATE SET
                        solved = 1,
                        score = excluded.score,
                        best_score = MAX(case_progress.best_score, excluded.best_score),
                        unlocked_assets_json = excluded.unlocked_assets_json,
                        tavily_unlocked = 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        case_id,
                        awarded,
                        new_best,
                        prog["attempts"],
                        json.dumps(prog["revealed_clues"]),
                        json.dumps(all_assets),
                        prog["shuffle_seed"],
                        now,
                    ),
                )

            report = self.tavily.search(
                case["tavily_query"],
                allow_live=False,
                fallback_report=case["fallback_tavily"],
            )
            return {
                **eval_res,
                "score_awarded": awarded,
                "streak": streak,
                "best_streak": best_streak,
                "answer_label": case["answer_label"],
                "explanation": case["explanation"],
                "tavily_report": report,
                "progress": self.get_case_progress(case_id),
            }

        new_attempts = prog["attempts"] + 1
        self._set_meta_int("streak", 0)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO case_progress
                (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    attempts = excluded.attempts,
                    updated_at = excluded.updated_at
                """,
                (
                    case_id,
                    prog["score"],
                    prog["best_score"],
                    new_attempts,
                    json.dumps(prog["revealed_clues"]),
                    json.dumps(prog["unlocked_assets"]),
                    1 if prog["tavily_unlocked"] else 0,
                    prog["shuffle_seed"],
                    now,
                ),
            )

        return {
            **eval_res,
            "score_awarded": 0,
            "streak": 0,
            "best_streak": best_streak,
            "progress": self.get_case_progress(case_id),
        }

    def reset_case(self, case_id: str) -> dict[str, Any]:
        prog = self.get_case_progress(case_id)
        new_seed = prog["shuffle_seed"] + 1
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO case_progress
                (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, explorer_peeked, updated_at)
                VALUES (?, 0, 0, ?, 0, '[]', '["chart"]', 0, ?, 0, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    solved = 0,
                    score = 0,
                    attempts = 0,
                    revealed_clues_json = '[]',
                    unlocked_assets_json = '["chart"]',
                    tavily_unlocked = 0,
                    shuffle_seed = excluded.shuffle_seed,
                    explorer_peeked = 0,
                    updated_at = excluded.updated_at
                """,
                (case_id, prog["best_score"], new_seed, now),
            )
        return self.get_case_progress(case_id)

    def reset_all_progress(self) -> dict[str, Any]:
        """Reset all case progress, scores, streaks, and unlocked plates for a fresh judge demo."""
        with self._connect() as conn:
            conn.execute("DELETE FROM case_progress")
            conn.execute("DELETE FROM detective_meta WHERE key IN ('streak', 'best_streak')")
        return self.get_overall_progress()

    def get_overall_progress(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM case_progress").fetchall()
            recent = conn.execute(
                "SELECT topic, wiki_path, year, language, peak_day, spike_multiplier, created_at "
                "FROM explore_history ORDER BY id DESC LIMIT 8"
            ).fetchall()

        per_case = {r["case_id"]: dict(r) for r in rows}
        solved_ids = [r["case_id"] for r in rows if r["solved"] and r["case_id"] in CASES_BY_ID]
        total_score = sum(int(r["best_score"]) for r in rows)
        streak = self._get_meta_int("streak", 0)
        best_streak = self._get_meta_int("best_streak", 0)

        return {
            "total_score": total_score,
            "solved_count": len(solved_ids),
            "total_cases": len(CASES),
            "solved_ids": solved_ids,
            "streak": streak,
            "best_streak": best_streak,
            "rank": _detective_rank(total_score, len(solved_ids)),
            "cases": {
                c["id"]: {
                    "solved": bool(per_case.get(c["id"], {}).get("solved", 0)),
                    "best_score": int(per_case.get(c["id"], {}).get("best_score", 0)),
                }
                for c in CASES
            },
            "wildcard_solved": bool(per_case.get("case-daily", {}).get("solved", 0)),
            "wildcard_best_score": int(per_case.get("case-daily", {}).get("best_score", 0)),
            "recent_investigations": [dict(r) for r in recent],
        }

    def _get_case_clickhouse_data(self, case: dict[str, Any], *, allow_live: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        daily_res = None
        for path_candidate in [case["wiki_path"], *case.get("fallback_wiki_paths", [])]:
            res = self.ch.get_daily_series(
                path_candidate,
                case["window_start"],
                case["window_end"],
                allow_live=allow_live,
                fallback_data=case["fallback_daily_series"],
            )
            if res["data"]:
                daily_res = res
                break

        if daily_res is None:
            daily_res = {
                "data": case["fallback_daily_series"],
                "sql": self.ch.build_daily_series_sql(case["wiki_path"], case["window_start"], case["window_end"]),
                "elapsed_ms": 0.0,
                "server_ms": 0.0,
                "wall_ms": 0.0,
                "rows_read": 0,
                "rows_note": "wiki.wikistat · 649.5B rows (local snapshot)",
                "source": "snapshot",
                "metrics": compute_spike_metrics(case["fallback_daily_series"]),
                "unit": "en.wikipedia daily views",
            }

        peak_day = daily_res["metrics"].get("peak_day") or case["spike_date"]
        lang_res = self.ch.get_language_breakdown(
            case["lang_paths"],
            case["window_start"],
            case["window_end"],
            peak_date=peak_day,
            allow_live=allow_live,
            fallback_data=case["fallback_lang_breakdown"],
        )
        return daily_res, lang_res

    def list_cases_summary(self) -> list[dict[str, Any]]:
        progress = self.get_overall_progress()
        out = []
        for c in CASES:
            daily_res, _ = self._get_case_clickhouse_data(c, allow_live=False)
            metrics = daily_res["metrics"]
            cached_assets = 0
            for a in c["assets"]:
                if a["kind"] == "lang_chart" or self.espresso.get_cached(a["slug"]) is not None:
                    cached_assets += 1
            p = progress["cases"].get(c["id"], {"solved": False, "best_score": 0})
            out.append(
                {
                    "id": c["id"],
                    "number": c["number"],
                    "title": c["title"],
                    "codename": c["codename"],
                    "difficulty": c["difficulty"],
                    "category": c["category"],
                    "location_hint": c["location_hint"],
                    "era_hint": c["era_hint"],
                    "spike_date": metrics.get("peak_day") or c["spike_date"],
                    "spike_multiplier": metrics["spike_multiplier"],
                    "spike_pct": metrics["spike_pct"],
                    "peak_views": metrics["peak_views"],
                    "asset_kinds": [a["tab_label"] for a in c["assets"]],
                    "cached_espresso_assets": cached_assets,
                    "total_assets": len(c["assets"]),
                    "solved": p["solved"],
                    "best_score": p["best_score"],
                }
            )
        return out

    def build_case_dossier(self, case_id: str, *, mode: str = "mystery", allow_live: bool = False, record_peek: bool = True) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        prog = self.get_case_progress(case_id)
        if mode == "explorer" and not prog["solved"] and record_peek:
            prog = self.mark_explorer_peeked(case_id)
        unlocked = (mode == "explorer") or prog["solved"]

        daily_res, lang_res = self._get_case_clickhouse_data(case, allow_live=allow_live)

        safe_daily = dict(daily_res)
        safe_lang = dict(lang_res)
        if not unlocked:
            safe_daily["sql"] = redact_sql_for_mystery(daily_res["sql"])
            safe_lang["sql"] = redact_sql_for_mystery(lang_res["sql"])

        unlocked_asset_ids = set(prog["unlocked_assets"])
        revealed_by_asset: dict[str, set[str]] = {}
        for item in prog["revealed_clues"]:
            revealed_by_asset.setdefault(str(item.get("asset_id", "")), set()).add(str(item.get("clue_id", "")))

        rendered_assets = []
        for asset in case["assets"]:
            cost = int(asset.get("unlock_cost", 0))
            plate_unlocked = unlocked or cost == 0 or (asset["id"] in unlocked_asset_ids)
            display_title = asset.get("solved_title", asset["title"]) if unlocked else asset["title"]

            if not plate_unlocked:
                rendered_assets.append(
                    {
                        "id": asset["id"],
                        "tab_label": asset["tab_label"],
                        "kind": asset["kind"],
                        "title": display_title,
                        "unlock_cost": cost,
                        "locked": True,
                        "photo": bool(asset.get("photo")),
                        "png_url": None,
                        "multilingual": bool(asset.get("multilingual")),
                        "language": asset.get("language", "en"),
                        "source": "locked",
                        "latency_ms": 0.0,
                        "svg": "",
                        "viewBox": "0 0 1024 688",
                        "clues": [],
                        "stats": {"text_count": 0, "spoiler_count": 0, "path_count": 0, "group_count": 0, "size_kb": 0},
                    }
                )
                continue

            prompt = get_asset_prompt(case, asset, daily_res["data"], lang_res["data"])
            slug = asset["slug"]

            if asset["kind"] == "lang_chart":
                raw_svg = render_fallback_asset_svg(
                    case, asset, daily_res["data"], lang_res["data"], lang_unit=lang_res.get("unit")
                )
                png_url = None
                source = "clickhouse_svg"
                latency_ms = lang_res.get("server_ms", 0.0)
            else:
                eres = self.espresso.get_cached(slug)
                if eres is None and allow_live:
                    try:
                        eres = self.espresso.generate(
                            prompt,
                            kind=asset["kind"],
                            labels=bool(asset.get("labels")),
                            language=asset.get("language"),
                            photo=bool(asset.get("photo")),
                            explicit_slug=slug,
                            allow_live=True,
                        )
                    except Exception:
                        eres = None

                if eres is not None:
                    raw_svg = eres["svg"]
                    png_url = eres["png_url"]
                    source = eres["source"]
                    latency_ms = eres["latency_ms"]
                else:
                    raw_svg = render_fallback_asset_svg(
                        case, asset, daily_res["data"], lang_res["data"], lang_unit=lang_res.get("unit")
                    )
                    png_url = None
                    source = "fallback_svg"
                    latency_ms = 0.0

            processed = process_svg(
                raw_svg,
                redact_keywords=case["redact_keywords"],
                prefix=asset["id"],
                strip_metadata=not unlocked,
                redact_unrevealed=not unlocked,
                asset_kind=asset["kind"],
                revealed_clue_ids=revealed_by_asset.get(asset["id"], set()),
            )
            # Keep real clue texts ONLY server-side!
            self._secret_clues[(case_id, asset["id"])] = processed["secret_clues_map"]

            rendered_assets.append(
                {
                    "id": asset["id"],
                    "tab_label": asset["tab_label"],
                    "kind": asset["kind"],
                    "title": display_title,
                    "unlock_cost": cost,
                    "locked": False,
                    "photo": bool(asset.get("photo")),
                    "png_url": png_url,
                    "multilingual": bool(asset.get("multilingual")),
                    "language": asset.get("language", "en"),
                    "source": source,
                    "latency_ms": latency_ms,
                    "svg": processed["svg"],
                    "viewBox": processed["viewBox"],
                    "clues": processed["clues"],
                    "stats": processed["stats"],
                }
            )

        tavily_unlocked = unlocked or prog["tavily_unlocked"]
        if tavily_unlocked:
            tavily_report = self.tavily.search(
                case["tavily_query"],
                allow_live=allow_live,
                fallback_report=case["fallback_tavily"],
            )
            tavily_locked = False
        else:
            tavily_report = {
                "locked": True,
                "unlock_cost": TAVILY_UNLOCK_COST,
                "teaser": f"Final master dispatch redacted until solved — or unlock early for -{TAVILY_UNLOCK_COST} pts.",
                "source_count": len(case["fallback_tavily"].get("results", [])),
            }
            tavily_locked = True

        lang_plate_unlocked = unlocked or ("lang_mix" in unlocked_asset_ids)
        public_choices, _ = build_shuffled_choices(case_id, case["choices"], prog["shuffle_seed"])

        return {
            "case": {
                "id": case["id"],
                "number": case["number"],
                "title": case["title"],
                "codename": case["codename"],
                "difficulty": case["difficulty"],
                "category": case["category"],
                "location_hint": case["location_hint"],
                "era_hint": case["era_hint"],
                "briefing": case["briefing"],
                "spike_date": daily_res["metrics"].get("peak_day") or case["spike_date"],
                "window_start": case["window_start"],
                "window_end": case["window_end"],
                "wiki_path": case["wiki_path"] if unlocked else "[REDACTED]",
                "answer_label": case["answer_label"] if unlocked else None,
                "explanation": case["explanation"] if unlocked else None,
                "choices": public_choices,
            },
            "mode": mode,
            "unlocked": unlocked,
            "progress": prog,
            "clickhouse": {
                "daily": safe_daily,
                "languages": safe_lang if lang_plate_unlocked else {**safe_lang, "data": [], "locked": True},
                "metrics": daily_res["metrics"],
            },
            "assets": rendered_assets,
            "tavily": {
                "locked": tavily_locked,
                "unlock_cost": TAVILY_UNLOCK_COST,
                "report": tavily_report,
            },
        }

    def _load_or_discover_wildcard(self, *, allow_live: bool = True, force_refresh: bool = False) -> dict[str, Any]:
        """Load persisted prewarmed Wildcard Anomaly snapshot from SQLite or discover live via ClickHouse."""
        if self._daily_cache is not None and not force_refresh:
            return self._daily_cache

        if not force_refresh:
            saved_raw = self._get_meta("wildcard_snapshot")
            if saved_raw:
                try:
                    snap = json.loads(saved_raw)
                    chart_eres = self.espresso.get_cached(snap["chart_slug"]) if snap.get("chart_slug") else None
                    xray_eres = self.espresso.get_cached(snap["xray_slug"]) if snap.get("xray_slug") else None
                    snap["chart_eres"] = chart_eres
                    snap["xray_eres"] = xray_eres
                    self._daily_cache = snap
                    return snap
                except Exception:
                    pass

        anom = self.ch.discover_daily_anomaly(allow_live=allow_live, force_refresh=force_refresh)
        wiki_path = anom["wiki_path"]
        answer_label = anom["answer_label"]
        daily_res = anom["daily"]
        lang_res = anom["languages"]
        metrics = daily_res["metrics"]
        peak_day = metrics.get("peak_day") or "2024-05-11"

        tavily_q = f"{answer_label} {peak_day} news why trending Wikipedia spike"
        tavily_rep = self.tavily.search(
            tavily_q,
            allow_live=allow_live,
            fallback_report={
                "query": tavily_q,
                "answer": (
                    f"ClickHouse's live anomaly detector spotted '{answer_label}' surging to "
                    f"{metrics['peak_views']:,} en.wikipedia daily views on {peak_day} "
                    f"({metrics['spike_multiplier']}× its baseline median)."
                ),
                "results": [
                    {
                        "title": f"{answer_label} — Wikipedia",
                        "url": f"https://en.wikipedia.org/wiki/{wiki_path}",
                        "content": f"Dynamically surfaced from wiki.wikistat ({anom['discovery_source']}).",
                    }
                ],
            },
        )

        chart_title = f"en.wikipedia Daily Views — Wildcard Anomaly ({peak_day[:7]})"
        chart_prompt = build_line_chart_prompt(chart_title, metrics["window_series"] or daily_res["data"])
        chart_slug = "wildcard_plate_chart"
        chart_eres = None
        try:
            chart_eres = self.espresso.generate(
                chart_prompt,
                kind="chart",
                explicit_slug=chart_slug,
                allow_live=allow_live,
                force_refresh=force_refresh,
            )
        except Exception:
            chart_eres = None

        xray_slug = "wildcard_plate_xray_en"
        xray_eres = None
        try:
            xray_eres = self.espresso.generate(
                answer_label,
                kind="drawing",
                labels=True,
                language="en",
                photo=True,
                explicit_slug=xray_slug,
                allow_live=allow_live,
                force_refresh=force_refresh,
            )
        except Exception:
            xray_eres = None

        raw_choices = [
            {"key": "target", "label": f"{answer_label} — Live ClickHouse trending surge ({peak_day})", "correct": True},
            *[{"key": f"decoy_{i}", "label": d, "correct": False} for i, d in enumerate(anom["decoys"][:3])],
        ]

        snap = {
            "id": "case-daily",
            "wiki_path": wiki_path,
            "answer_label": answer_label,
            "accepted_answers": [answer_label.lower(), wiki_path.lower().replace("_", " ")],
            "category": anom["category"],
            "raw_choices": raw_choices,
            "peak_day": peak_day,
            "discovery_sql": anom["discovery_sql"],
            "discovery_source": anom["discovery_source"],
            "daily": daily_res,
            "languages": lang_res,
            "tavily_report": tavily_rep,
            "chart_title": chart_title,
            "chart_slug": chart_slug if chart_eres else None,
            "xray_slug": xray_slug if xray_eres else None,
            "redact_keywords": [answer_label, *answer_label.split()],
        }

        # Persist serializable snapshot to SQLite so server restarts load Wildcard in ~15ms!
        if allow_live:
            self._set_meta("wildcard_snapshot", json.dumps(snap))

        snap["chart_eres"] = chart_eres
        snap["xray_eres"] = xray_eres
        self._daily_cache = snap
        return snap

    def build_daily_case(
        self,
        *,
        mode: str = "mystery",
        allow_live: bool = True,
        force_refresh: bool = False,
        record_peek: bool = True,
    ) -> dict[str, Any]:
        """Build the ★ Wildcard Anomaly dossier with full paid progression & zero DevTools leaks."""
        dc = self._load_or_discover_wildcard(allow_live=allow_live, force_refresh=force_refresh)
        prog = self.get_case_progress("case-daily")
        if mode == "explorer" and not prog["solved"] and record_peek:
            prog = self.mark_explorer_peeked("case-daily")
        unlocked = (mode == "explorer") or prog["solved"]

        safe_daily = dict(dc["daily"])
        safe_lang = dict(dc["languages"])
        if not unlocked:
            safe_daily["sql"] = redact_sql_for_mystery(dc["daily"]["sql"])
            safe_lang["sql"] = redact_sql_for_mystery(dc["languages"]["sql"])

        unlocked_asset_ids = set(prog["unlocked_assets"])
        revealed_by_asset: dict[str, set[str]] = {}
        for item in prog["revealed_clues"]:
            revealed_by_asset.setdefault(str(item.get("asset_id", "")), set()).add(str(item.get("clue_id", "")))

        assets_out: list[dict[str, Any]] = []

        # 1. Attention Curve (Free)
        chart_raw = dc["chart_eres"]["svg"] if dc.get("chart_eres") else render_fallback_line_chart(dc["chart_title"], dc["daily"]["data"])
        chart_proc = process_svg(
            chart_raw,
            redact_keywords=dc["redact_keywords"],
            prefix="daily_chart",
            strip_metadata=not unlocked,
            redact_unrevealed=not unlocked,
            asset_kind="chart",
            revealed_clue_ids=revealed_by_asset.get("chart", set()),
        )
        self._secret_clues[("case-daily", "chart")] = chart_proc["secret_clues_map"]
        assets_out.append(
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "title": dc["chart_title"],
                "unlock_cost": 0,
                "locked": False,
                "photo": False,
                "png_url": None,
                "multilingual": False,
                "language": "en",
                "source": dc["chart_eres"]["source"] if dc.get("chart_eres") else "clickhouse_svg",
                "latency_ms": dc["chart_eres"]["latency_ms"] if dc.get("chart_eres") else 0.0,
                "svg": chart_proc["svg"],
                "viewBox": chart_proc["viewBox"],
                "clues": chart_proc["clues"],
                "stats": chart_proc["stats"],
            }
        )

        # 2. Language Mix (-60 pts)
        lang_unlocked = unlocked or ("lang_mix" in unlocked_asset_ids)
        if lang_unlocked:
            lang_raw = render_fallback_bar_chart(
                "3-Day Peak Window Views Across Wikipedia Editions",
                dc["languages"]["data"],
                subtitle=f"ClickHouse wiki.wikistat · {dc['languages'].get('unit', '')}",
            )
            lang_proc = process_svg(
                lang_raw,
                redact_keywords=dc["redact_keywords"],
                prefix="daily_lang",
                strip_metadata=not unlocked,
                redact_unrevealed=not unlocked,
                asset_kind="lang_chart",
                revealed_clue_ids=revealed_by_asset.get("lang_mix", set()),
            )
            self._secret_clues[("case-daily", "lang_mix")] = lang_proc["secret_clues_map"]
            assets_out.append(
                {
                    "id": "lang_mix",
                    "tab_label": "Language Mix",
                    "kind": "lang_chart",
                    "title": "3-Day Peak Window Views Across Wikipedia Editions",
                    "unlock_cost": 60,
                    "locked": False,
                    "photo": False,
                    "png_url": None,
                    "multilingual": False,
                    "language": "en",
                    "source": "clickhouse_svg",
                    "latency_ms": dc["languages"].get("server_ms", 0.0),
                    "svg": lang_proc["svg"],
                    "viewBox": lang_proc["viewBox"],
                    "clues": lang_proc["clues"],
                    "stats": lang_proc["stats"],
                }
            )
        else:
            assets_out.append(
                {
                    "id": "lang_mix",
                    "tab_label": "Language Mix",
                    "kind": "lang_chart",
                    "title": "3-Day Peak Window Views Across Wikipedia Editions",
                    "unlock_cost": 60,
                    "locked": True,
                    "photo": False,
                    "png_url": None,
                    "multilingual": False,
                    "language": "en",
                    "source": "locked",
                    "latency_ms": 0.0,
                    "svg": "",
                    "viewBox": "0 0 1024 688",
                    "clues": [],
                    "stats": {"text_count": 0, "spoiler_count": 0, "path_count": 0, "group_count": 0, "size_kb": 0},
                }
            )

        # 3. 55-Lang X-Ray (-125 pts)
        xray_unlocked = unlocked or ("xray" in unlocked_asset_ids)
        if xray_unlocked:
            xray_raw = (
                dc["xray_eres"]["svg"]
                if dc.get("xray_eres")
                else render_fallback_xray("Wildcard X-Ray Plate — Subject Anatomy", dc["answer_label"], [], language="en")
            )
            xray_proc = process_svg(
                xray_raw,
                redact_keywords=dc["redact_keywords"],
                prefix="daily_xray",
                strip_metadata=not unlocked,
                redact_unrevealed=not unlocked,
                asset_kind="drawing",
                revealed_clue_ids=revealed_by_asset.get("xray", set()),
            )
            self._secret_clues[("case-daily", "xray")] = xray_proc["secret_clues_map"]
            assets_out.append(
                {
                    "id": "xray",
                    "tab_label": "55-Lang X-Ray",
                    "kind": "drawing",
                    "title": f"Wildcard X-Ray — {dc['answer_label']}" if unlocked else "Wildcard X-Ray Plate — Subject Anatomy",
                    "unlock_cost": 125,
                    "locked": False,
                    "photo": True,
                    "png_url": dc["xray_eres"]["png_url"] if dc.get("xray_eres") else None,
                    "multilingual": True,
                    "language": "en",
                    "source": dc["xray_eres"]["source"] if dc.get("xray_eres") else "fallback_svg",
                    "latency_ms": dc["xray_eres"]["latency_ms"] if dc.get("xray_eres") else 0.0,
                    "svg": xray_proc["svg"],
                    "viewBox": xray_proc["viewBox"],
                    "clues": xray_proc["clues"],
                    "stats": xray_proc["stats"],
                }
            )
        else:
            assets_out.append(
                {
                    "id": "xray",
                    "tab_label": "55-Lang X-Ray",
                    "kind": "drawing",
                    "title": "Wildcard X-Ray Plate — Subject Anatomy",
                    "unlock_cost": 125,
                    "locked": True,
                    "photo": True,
                    "png_url": None,
                    "multilingual": True,
                    "language": "en",
                    "source": "locked",
                    "latency_ms": 0.0,
                    "svg": "",
                    "viewBox": "0 0 1024 688",
                    "clues": [],
                    "stats": {"text_count": 0, "spoiler_count": 0, "path_count": 0, "group_count": 0, "size_kb": 0},
                }
            )

        tavily_unlocked = unlocked or prog["tavily_unlocked"]
        public_choices, _ = build_shuffled_choices("case-daily", dc["raw_choices"], prog["shuffle_seed"])

        ch_payload: dict[str, Any] = {
            "daily": safe_daily,
            "languages": safe_lang if lang_unlocked else {**safe_lang, "data": [], "locked": True},
            "metrics": dc["daily"]["metrics"],
        }
        # Only expose discovery_sql once unlocked (zero DevTools leak in Mystery mode!)
        if unlocked:
            ch_payload["discovery_sql"] = dc["discovery_sql"]

        return {
            "case": {
                "id": "case-daily",
                "number": "★",
                "title": "★ Wildcard Anomaly",
                "codename": "WILDCARD ARCHIVE // CLICKHOUSE 649.5B ROWS",
                "difficulty": "Live Wildcard",
                "category": dc["category"] if unlocked else "Global Curiosity Spike",
                "location_hint": "Auto-Discovered from 649.5B Rows",
                "era_hint": f"Peak {dc['peak_day']}",
                "briefing": (
                    "This mystery was NOT hand-curated! ClickHouse dynamically scanned wiki.wikistat to surface "
                    f"a real attention anomaly peaking on {dc['peak_day']} (+{dc['daily']['metrics']['spike_pct']:,}%). "
                    "Start with the free Attention Curve, then unlock Language Mix (-60), 55-Lang X-Ray (-125), "
                    "or the Tavily Field Report (-150) to crack the anomaly."
                ),
                "spike_date": dc["peak_day"],
                "wiki_path": dc["wiki_path"] if unlocked else "[REDACTED]",
                "answer_label": dc["answer_label"] if unlocked else None,
                "explanation": dc["tavily_report"].get("answer") if unlocked else None,
                "choices": public_choices,
            },
            "mode": mode,
            "unlocked": unlocked,
            "is_daily": True,
            "progress": prog,
            "clickhouse": ch_payload,
            "assets": assets_out,
            "tavily": {
                "locked": not tavily_unlocked,
                "unlock_cost": TAVILY_UNLOCK_COST,
                "report": dc["tavily_report"]
                if tavily_unlocked
                else {
                    "locked": True,
                    "unlock_cost": TAVILY_UNLOCK_COST,
                    "teaser": f"Field dispatch redacted until solved — or unlock early for -{TAVILY_UNLOCK_COST} pts.",
                },
            },
        }

    def submit_daily_guess(self, guess_text: str = "", choice_id: str | None = None) -> dict[str, Any]:
        dc = self._load_or_discover_wildcard(allow_live=False)
        prog = self.get_case_progress("case-daily")
        public_choices, correct_choice_id = build_shuffled_choices("case-daily", dc["raw_choices"], prog["shuffle_seed"])
        eval_res = evaluate_guess(
            dc,
            guess_text=guess_text,
            choice_id=choice_id,
            correct_choice_id=correct_choice_id,
            public_choices=public_choices,
        )
        now = datetime.now(timezone.utc).isoformat()
        streak = self._get_meta_int("streak", 0)
        best_streak = self._get_meta_int("best_streak", 0)

        if eval_res["correct"]:
            awarded = 0 if prog["explorer_peeked"] else prog["potential_score"]
            if not prog["solved"] and not prog["explorer_peeked"]:
                streak += 1
                best_streak = max(best_streak, streak)
                self._set_meta_int("streak", streak)
                self._set_meta_int("best_streak", best_streak)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO case_progress
                    (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                    VALUES ('case-daily', 1, ?, ?, ?, ?, '["chart","lang_mix","xray"]', 1, ?, ?)
                    ON CONFLICT(case_id) DO UPDATE SET
                        solved = 1,
                        score = excluded.score,
                        best_score = MAX(case_progress.best_score, excluded.best_score),
                        unlocked_assets_json = '["chart","lang_mix","xray"]',
                        tavily_unlocked = 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        awarded,
                        max(prog["best_score"], awarded),
                        prog["attempts"],
                        json.dumps(prog["revealed_clues"]),
                        prog["shuffle_seed"],
                        now,
                    ),
                )
            return {
                **eval_res,
                "score_awarded": awarded,
                "streak": streak,
                "best_streak": best_streak,
                "answer_label": dc["answer_label"],
                "explanation": dc["tavily_report"].get("answer", ""),
                "tavily_report": dc["tavily_report"],
                "progress": self.get_case_progress("case-daily"),
                "overall_progress": self.get_overall_progress(),
            }

        new_attempts = prog["attempts"] + 1
        self._set_meta_int("streak", 0)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO case_progress
                (case_id, solved, score, best_score, attempts, revealed_clues_json, unlocked_assets_json, tavily_unlocked, shuffle_seed, updated_at)
                VALUES ('case-daily', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET
                    attempts = excluded.attempts,
                    updated_at = excluded.updated_at
                """,
                (
                    prog["score"],
                    prog["best_score"],
                    new_attempts,
                    json.dumps(prog["revealed_clues"]),
                    json.dumps(prog["unlocked_assets"]),
                    1 if prog["tavily_unlocked"] else 0,
                    prog["shuffle_seed"],
                    now,
                ),
            )
        return {
            **eval_res,
            "score_awarded": 0,
            "streak": 0,
            "best_streak": best_streak,
            "progress": self.get_case_progress("case-daily"),
            "overall_progress": self.get_overall_progress(),
        }

    def relabel_visual(
        self,
        *,
        language: str,
        case_id: str | None = None,
        asset_id: str | None = None,
        subject: str | None = None,
        mode: str = "explorer",
        allow_live: bool = True,
    ) -> dict[str, Any]:
        lang = (language or "en").strip()
        redact_keywords: list[str] = []
        title = ""
        fallback_parts: list[str] = []
        slug: str | None = None
        unlocked = True
        revealed_ids: set[str] = set()

        if case_id == "case-daily":
            dc = self._load_or_discover_wildcard(allow_live=False)
            prog = self.get_case_progress("case-daily")
            unlocked = (mode == "explorer") or prog["solved"]
            subject = dc["answer_label"]
            title = f"Wildcard X-Ray ({lang.upper()})"
            redact_keywords = dc["redact_keywords"]
            slug = f"wildcard_plate_xray_{lang}"
        elif case_id and case_id in CASES_BY_ID:
            case = CASES_BY_ID[case_id]
            prog = self.get_case_progress(case_id)
            unlocked = (mode == "explorer") or prog["solved"]
            asset = next((a for a in case["assets"] if a["id"] == (asset_id or "xray")), case["assets"][-1])
            subject = asset.get("prompt") or case["answer_label"]
            title = f"{asset.get('solved_title', asset['title']) if unlocked else asset['title']} ({lang.upper()})"
            redact_keywords = case["redact_keywords"]
            fallback_parts = asset.get("fallback_parts", [])
            slug = asset["slug"] if lang == "en" else f"{asset['slug']}_{lang}"
        else:
            subject = (subject or "an espresso machine").strip()
            title = f"Multilingual X-Ray — {subject} ({lang.upper()})"
            redact_keywords = [subject]

        eres = None
        err_msg = None
        try:
            eres = self.espresso.generate(
                subject,
                kind="drawing",
                labels=True,
                language=lang,
                photo=True,
                explicit_slug=slug,
                allow_live=allow_live,
            )
        except Exception as exc:
            eres = None
            err_msg = str(exc)

        if eres is not None:
            raw_svg = eres["svg"]
            png_url = eres["png_url"]
            source = eres["source"]
            latency_ms = eres["latency_ms"]
        else:
            raw_svg = render_fallback_xray(title, subject, fallback_parts, language=lang)
            png_url = None
            source = "fallback_svg"
            latency_ms = 0.0

        processed = process_svg(
            raw_svg,
            redact_keywords=redact_keywords,
            prefix=f"lang_{lang}",
            strip_metadata=not unlocked,
            redact_unrevealed=not unlocked,
            asset_kind="drawing",
            revealed_clue_ids=revealed_ids,
        )
        if case_id and asset_id:
            self._secret_clues[(case_id, asset_id)] = processed["secret_clues_map"]

        return {
            "subject": subject if unlocked else "[REDACTED]",
            "language": lang,
            "title": title,
            "source": source,
            "latency_ms": latency_ms,
            "png_url": png_url,
            "photo": True,
            "svg": processed["svg"],
            "viewBox": processed["viewBox"],
            "clues": processed["clues"],
            "stats": processed["stats"],
            "warning": err_msg,
        }

    def run_free_explore(
        self,
        *,
        topic: str,
        year: int = 2024,
        language: str = "en",
        allow_live: bool = True,
        generate_visuals: bool = True,
    ) -> dict[str, Any]:
        wiki_path = normalize_wiki_path(topic)
        if not wiki_path:
            raise ValueError("Please provide a Wikipedia topic to investigate.")
        human_topic = wiki_path.replace("_", " ")
        year_int = max(2016, min(2026, int(year)))

        synthetic_fallback = [
            {"day": f"{year_int}-06-{d:02d}", "views": 1800 + (d * 90) + (19500 if d == 15 else 0)}
            for d in range(1, 26)
        ]

        ch_res = self.ch.find_topic_spike(
            wiki_path,
            year_int,
            allow_live=allow_live,
            fallback_data=synthetic_fallback if not allow_live else None,
        )
        metrics = ch_res["metrics"]
        if not ch_res["data"]:
            return {
                "found": False,
                "topic": human_topic,
                "wiki_path": wiki_path,
                "year": year_int,
                "message": (
                    f"No English Wikipedia rows found for '{wiki_path}' in {year_int}. "
                    "Try exact Wikipedia capitalization (e.g. 'Mount_Fuji', 'Eiffel_Tower', 'DNA', 'Volcano')."
                ),
                "clickhouse": ch_res,
            }

        peak_day = metrics["peak_day"] or f"{year_int}-06-15"
        window_series = metrics["window_series"] or ch_res["data"][:25]

        tavily_query = f"{human_topic} {peak_day} news why trending spike"
        tavily_report = self.tavily.search(
            tavily_query,
            allow_live=allow_live,
            fallback_report={
                "query": tavily_query,
                "answer": (
                    f"ClickHouse detected a {metrics['spike_multiplier']}× Wikipedia attention surge for "
                    f"'{human_topic}' peaking on {peak_day} ({metrics['peak_views']:,} en.wikipedia daily views vs "
                    f"{metrics['median_views']:,} baseline median)."
                ),
                "results": [
                    {
                        "title": f"{human_topic} — Wikipedia",
                        "url": f"https://en.wikipedia.org/wiki/{wiki_path}",
                        "content": f"Primary Wikipedia entry analyzed across 649.5B rows in wiki.wikistat for {year_int}.",
                    }
                ],
            },
        )

        chart_title = f"en.wikipedia Daily Views — {human_topic} ({year_int} Spike)"
        chart_prompt = build_line_chart_prompt(chart_title, window_series)
        chart_eres = None
        if generate_visuals:
            try:
                chart_eres = self.espresso.generate(chart_prompt, kind="chart", allow_live=allow_live)
            except Exception:
                chart_eres = None

        chart_svg_raw = chart_eres["svg"] if chart_eres else render_fallback_line_chart(chart_title, window_series)
        chart_proc = process_svg(chart_svg_raw, redact_keywords=[human_topic], prefix="exp_chart")

        xray_prompt = human_topic
        xray_eres = None
        if generate_visuals:
            try:
                xray_eres = self.espresso.generate(
                    xray_prompt,
                    kind="drawing",
                    labels=True,
                    language=language,
                    photo=True,
                    allow_live=allow_live,
                )
            except Exception:
                xray_eres = None

        xray_title = f"X-Ray Visual — {human_topic} ({language.upper()})"
        xray_svg_raw = (
            xray_eres["svg"]
            if xray_eres
            else render_fallback_xray(xray_title, human_topic, [], language=language)
        )
        xray_proc = process_svg(xray_svg_raw, redact_keywords=[human_topic], prefix="exp_xray")

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO explore_history (topic, wiki_path, year, language, peak_day, spike_multiplier, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (human_topic, wiki_path, year_int, language, peak_day, metrics["spike_multiplier"], now),
            )

        return {
            "found": True,
            "topic": human_topic,
            "wiki_path": wiki_path,
            "year": year_int,
            "language": language,
            "clickhouse": {
                "daily": ch_res,
                "metrics": metrics,
            },
            "tavily": tavily_report,
            "assets": [
                {
                    "id": "chart",
                    "tab_label": "Attention Curve",
                    "kind": "chart",
                    "title": chart_title,
                    "prompt": chart_prompt,
                    "photo": False,
                    "png_url": None,
                    "multilingual": False,
                    "language": "en",
                    "source": chart_eres["source"] if chart_eres else "fallback_svg",
                    "latency_ms": chart_eres["latency_ms"] if chart_eres else 0.0,
                    "svg": chart_proc["svg"],
                    "viewBox": chart_proc["viewBox"],
                    "clues": chart_proc["clues"],
                    "stats": chart_proc["stats"],
                },
                {
                    "id": "xray",
                    "tab_label": f"X-Ray ({language.upper()})",
                    "kind": "drawing",
                    "title": xray_title,
                    "prompt": xray_prompt,
                    "photo": True,
                    "png_url": xray_eres["png_url"] if xray_eres else None,
                    "multilingual": True,
                    "language": language,
                    "source": xray_eres["source"] if xray_eres else "fallback_svg",
                    "latency_ms": xray_eres["latency_ms"] if xray_eres else 0.0,
                    "svg": xray_proc["svg"],
                    "viewBox": xray_proc["viewBox"],
                    "clues": xray_proc["clues"],
                    "stats": xray_proc["stats"],
                },
            ],
        }


def make_handler(state: AppState) -> type[BaseHTTPRequestHandler]:
    class DataDetectiveHandler(BaseHTTPRequestHandler):
        server_version = "DataDetective/3.0"

        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("QUIET_LOGS") == "1":
                return
            super().log_message(format, *args)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str | None = None) -> None:
            if not path.exists() or not path.is_file():
                self._send_json({"error": "Not found"}, status=404)
                return
            data = path.read_bytes()
            ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
                ctype = f"{ctype}; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 1_000_000))
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_file(STATIC_DIR / "index.html", "text/html")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                safe = (STATIC_DIR / rel).resolve()
                if not str(safe).startswith(str(STATIC_DIR.resolve())):
                    self._send_json({"error": "Forbidden"}, status=403)
                    return
                self._send_file(safe)
                return

            if path.startswith("/assets/"):
                rel = path[len("/assets/") :]
                safe = (state.assets_dir / rel).resolve()
                if not str(safe).startswith(str(state.assets_dir.resolve())):
                    self._send_json({"error": "Forbidden"}, status=403)
                    return
                self._send_file(safe)
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "status": "ok",
                        "service": "data-detective",
                        "dataset": "wiki.wikistat (649.5B rows)",
                        "clickhouse": state.ch.get_cache_stats(),
                        "espresso": state.espresso.get_cache_stats(),
                        "tavily": state.tavily.get_cache_stats(),
                    }
                )
                return

            if path == "/api/languages":
                self._send_json({"languages": SUPPORTED_LANGUAGES, "total_supported_by_espresso": 55})
                return

            if path == "/api/progress":
                self._send_json(state.get_overall_progress())
                return

            if path == "/api/cases":
                self._send_json({"cases": state.list_cases_summary(), "progress": state.get_overall_progress()})
                return

            if path == "/api/daily-case":
                mode = (qs.get("mode", ["mystery"])[0] or "mystery").lower()
                if mode not in ("mystery", "explorer"):
                    mode = "mystery"
                allow_live = qs.get("live", ["1"])[0] not in ("0", "false", "no")
                force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                try:
                    dossier = state.build_daily_case(mode=mode, allow_live=allow_live, force_refresh=force)
                    self._send_json(dossier)
                except Exception as exc:
                    self._send_json({"error": f"Wildcard anomaly failed: {exc}"}, status=500)
                return

            if path.startswith("/api/cases/"):
                case_id = path[len("/api/cases/") :].strip("/")
                if case_id == "case-daily":
                    mode = (qs.get("mode", ["mystery"])[0] or "mystery").lower()
                    allow_live = qs.get("live", ["1"])[0] not in ("0", "false", "no")
                    self._send_json(state.build_daily_case(mode=mode, allow_live=allow_live))
                    return
                if case_id not in CASES_BY_ID:
                    self._send_json({"error": f"Unknown case '{case_id}'"}, status=404)
                    return
                mode = (qs.get("mode", ["mystery"])[0] or "mystery").lower()
                if mode not in ("mystery", "explorer"):
                    mode = "mystery"
                allow_live = qs.get("live", ["0"])[0] in ("1", "true", "yes")
                dossier = state.build_case_dossier(case_id, mode=mode, allow_live=allow_live)
                self._send_json(dossier)
                return

            self._send_json({"error": f"Unknown endpoint {path}"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON body: {exc}"}, status=400)
                return

            if path == "/api/progress/reset":
                prog = state.reset_all_progress()
                self._send_json({"ok": True, "progress": prog, "cases": state.list_cases_summary()})
                return

            if path == "/api/daily-case":
                mode = str(body.get("mode", "mystery")).lower()
                allow_live = bool(body.get("allow_live", True))
                force = bool(body.get("refresh", False))
                try:
                    self._send_json(state.build_daily_case(mode=mode, allow_live=allow_live, force_refresh=force))
                except Exception as exc:
                    self._send_json({"error": f"Wildcard anomaly failed: {exc}"}, status=500)
                return

            if path == "/api/daily-case/unlock":
                prog = state.unlock_evidence_plate("case-daily", str(body.get("asset_id", "")).strip())
                self._send_json({"ok": True, "progress": prog})
                return

            if path == "/api/daily-case/clue":
                res = state.record_clue_reveal(
                    "case-daily",
                    asset_id=str(body.get("asset_id", "chart")),
                    clue_id=str(body.get("clue_id", "")),
                    spoiler=bool(body.get("spoiler", False)),
                )
                self._send_json(res)
                return

            if path == "/api/daily-case/guess":
                res = state.submit_daily_guess(
                    guess_text=str(body.get("guess", "")),
                    choice_id=body.get("choice_id"),
                )
                self._send_json(res)
                return

            if path == "/api/daily-case/reset":
                prog = state.reset_case("case-daily")
                self._send_json({"ok": True, "progress": prog, "overall_progress": state.get_overall_progress()})
                return

            if path.startswith("/api/cases/"):
                parts = [p for p in path[len("/api/cases/") :].split("/") if p]
                if len(parts) == 2 and parts[0] == "case-daily":
                    action = parts[1]
                    if action == "unlock":
                        prog = state.unlock_evidence_plate("case-daily", str(body.get("asset_id", "")).strip())
                        self._send_json({"ok": True, "progress": prog})
                        return
                    if action == "guess":
                        self._send_json(
                            state.submit_daily_guess(
                                guess_text=str(body.get("guess", "")),
                                choice_id=body.get("choice_id"),
                            )
                        )
                        return
                    if action == "clue":
                        res = state.record_clue_reveal(
                            "case-daily",
                            asset_id=str(body.get("asset_id", "chart")),
                            clue_id=str(body.get("clue_id", "")),
                            spoiler=bool(body.get("spoiler", False)),
                        )
                        self._send_json(res)
                        return
                    if action == "reset":
                        prog = state.reset_case("case-daily")
                        self._send_json({"ok": True, "progress": prog, "overall_progress": state.get_overall_progress()})
                        return

                if len(parts) == 2 and parts[0] in CASES_BY_ID:
                    case_id, action = parts
                    if action == "unlock":
                        asset_id = str(body.get("asset_id", "")).strip()
                        prog = state.unlock_evidence_plate(case_id, asset_id)
                        self._send_json({"ok": True, "progress": prog})
                        return
                    if action == "clue":
                        res = state.record_clue_reveal(
                            case_id,
                            asset_id=str(body.get("asset_id", "chart")),
                            clue_id=str(body.get("clue_id", "")),
                            spoiler=bool(body.get("spoiler", False)),
                        )
                        self._send_json(res)
                        return
                    if action == "guess":
                        res = state.submit_guess(
                            case_id,
                            guess_text=str(body.get("guess", "")),
                            choice_id=body.get("choice_id"),
                        )
                        res["overall_progress"] = state.get_overall_progress()
                        self._send_json(res)
                        return
                    if action == "reset":
                        prog = state.reset_case(case_id)
                        self._send_json({"ok": True, "progress": prog, "overall_progress": state.get_overall_progress()})
                        return
                self._send_json({"error": "Invalid case action"}, status=404)
                return

            if path == "/api/espresso/relabel":
                allow_live = bool(body.get("allow_live", True))
                res = state.relabel_visual(
                    language=str(body.get("language", "en")),
                    case_id=body.get("case_id"),
                    asset_id=body.get("asset_id"),
                    subject=body.get("subject"),
                    mode=str(body.get("mode", "explorer")),
                    allow_live=allow_live,
                )
                self._send_json(res)
                return

            if path == "/api/explore":
                try:
                    res = state.run_free_explore(
                        topic=str(body.get("topic", "")),
                        year=int(body.get("year", 2024)),
                        language=str(body.get("language", "en")),
                        allow_live=bool(body.get("allow_live", True)),
                        generate_visuals=bool(body.get("generate_visuals", True)),
                    )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": f"Exploration failed: {exc}"}, status=500)
                return

            self._send_json({"error": f"Unknown POST endpoint {path}"}, status=404)

    return DataDetectiveHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8002,
    db_path: Path = DEFAULT_DB_PATH,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
) -> tuple[ThreadingHTTPServer, AppState]:
    state = AppState(db_path=db_path, assets_dir=assets_dir)
    handler = make_handler(state)
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd, state


def main() -> int:
    port = int(os.environ.get("PORT", "8002"))
    host = os.environ.get("HOST", "0.0.0.0")
    httpd, state = create_server(host=host, port=port)
    print(f"Data Detective running at http://127.0.0.1:{port}")
    print(f"  ClickHouse: {state.ch.get_cache_stats()}")
    print(f"  Espresso:   {state.espresso.get_cache_stats()}")
    print(f"  Tavily:     {state.tavily.get_cache_stats()}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Data Detective...")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
