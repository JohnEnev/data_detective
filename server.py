#!/usr/bin/env python3
"""
Data Detective — pure Python stdlib HTTP server.

Game state is NOT stored on the server. Every case's progress lives in an HMAC-signed
token (see player_state.py) that the browser keeps in localStorage and sends with each
request. The server only verifies tokens, applies a move, and returns a new token.

Paid upstream APIs (F13 Espresso, Tavily) are only called live when the request carries
a valid X-Admin-Token; anonymous players are served from the committed cache. Live
ClickHouse playground queries (free) are allowed for Free Explore, behind a per-IP limit.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PUBLIC_DIR = BASE_DIR / "public"
DEFAULT_DB_PATH = BASE_DIR / "cache.db"
DEFAULT_ASSETS_DIR = BASE_DIR / "assets"

from cases import (  # noqa: E402
    CASES,
    CASES_BY_ID,
    TAVILY_UNLOCK_COST,
    build_shuffled_choices,
    evaluate_guess,
    get_asset_prompt,
    render_fallback_asset_svg,
    render_fallback_line_chart,
)
from clickhouse_client import ClickHouseClient, compute_spike_metrics, load_env_files, normalize_wiki_path  # noqa: E402
from espresso_client import SUPPORTED_LANGUAGES, EspressoClient, build_line_chart_prompt  # noqa: E402
from player_state import media_id, new_state, sign_state, verify_state  # noqa: E402
from svg_processor import process_svg  # noqa: E402
from tavily_client import TavilyClient  # noqa: E402

PUBLIC_URL = "https://datadetective-zeta.vercel.app"
DAILY_EPOCH = date(2026, 12, 1)  # Daily Case #1
DAILY_MAX_MISSES = 3
BASE_BOUNTY = 1000
BOUNTY_FLOOR = 150

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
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


def daily_pick(day: date) -> dict[str, Any]:
    """Deterministic daily case for a UTC date: a fresh shuffle of the case pool each cycle."""
    ids = [c["id"] for c in CASES]
    number = (day - DAILY_EPOCH).days + 1
    cycle, pos = divmod(max(number - 1, 0), len(ids))
    order = sorted(ids, key=lambda cid: hashlib.sha256(f"dd-daily:{cycle}:{cid}".encode()).hexdigest())
    case_id = order[pos]
    seed = 1 + int(hashlib.sha256(f"dd-daily-seed:{day.isoformat()}".encode()).hexdigest(), 16) % 9973
    return {"date": day.isoformat(), "number": number, "case_id": case_id, "seed": seed}


class RateLimiter:
    """Tiny in-memory token bucket per (bucket, client ip). Per-process only (best effort on serverless)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}

    def allow(self, bucket: str, ip: str, capacity: int, per_seconds: float) -> tuple[bool, int]:
        now = time.monotonic()
        rate = capacity / per_seconds
        with self._lock:
            if len(self._buckets) > 20_000:
                self._buckets.clear()
            tokens, last = self._buckets.get((bucket, ip), (float(capacity), now))
            tokens = min(float(capacity), tokens + (now - last) * rate)
            if tokens < 1.0:
                self._buckets[(bucket, ip)] = (tokens, now)
                return False, max(1, int((1.0 - tokens) / rate) + 1)
            self._buckets[(bucket, ip)] = (tokens - 1.0, now)
            return True, 0


# (capacity, per_seconds) per route bucket
RATE_LIMITS: dict[str, tuple[int, float]] = {
    "explore": (6, 60.0),  # live ClickHouse scan of a full year
    "relabel": (12, 60.0),
    "game": (120, 60.0),  # dossier / unlock / clue / guess / reset
}


class GameError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class AppState:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH, assets_dir: Path = DEFAULT_ASSETS_DIR) -> None:
        load_env_files(BASE_DIR)
        self.db_path = Path(db_path)
        self.assets_dir = Path(assets_dir)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.ch = ClickHouseClient(self.db_path, base_dir=BASE_DIR)
        self.espresso = EspressoClient(self.db_path, self.assets_dir, base_dir=BASE_DIR)
        self.tavily = TavilyClient(self.db_path, base_dir=BASE_DIR)
        # Pure-function caches (identical for every player): processed clue maps per plate.
        self._secret_clues: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ admin / media

    @staticmethod
    def is_admin(token: str | None) -> bool:
        expected = os.environ.get("ADMIN_TOKEN", "").strip()
        return bool(expected) and bool(token) and hmac.compare_digest(expected, token.strip())

    def media_url(self, png_file: str | None) -> str | None:
        if not png_file or not (self.assets_dir / png_file).is_file():
            return None
        return f"/media/{media_id(png_file)}.png"

    def resolve_media(self, mid: str) -> Path | None:
        for png in self.assets_dir.glob("*.png"):
            if hmac.compare_digest(media_id(png.name), mid):
                return png
        return None

    # ------------------------------------------------------------------ state helpers

    def load_state(self, case_id: str, token: str | None, *, daily: str | None = None) -> tuple[dict[str, Any], bool]:
        """Verify a player token. Returns (state, was_reset). Invalid/missing tokens start fresh."""
        st = verify_state(token, case_id)
        if daily is not None:
            pick = daily_pick(date.fromisoformat(daily))
            if pick["case_id"] != case_id:
                raise GameError("That is not the daily case for this date.", 400)
            if st is None or st.get("daily") != daily:
                return new_state(case_id, daily=daily, seed=pick["seed"]), bool(token)
            return st, False
        if st is None:
            return new_state(case_id), bool(token)
        return st, False

    @staticmethod
    def _asset_label_and_cost(case: dict[str, Any], asset_id: str) -> tuple[str, int]:
        if asset_id == "tavily":
            return "Tavily Dispatch", TAVILY_UNLOCK_COST
        for a in case["assets"]:
            if a["id"] == asset_id:
                return a["tab_label"], int(a.get("unlock_cost", 0))
        return asset_id, 0

    def score_breakdown(self, case: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
        """Single source of truth for the case bounty & itemized deductions."""
        if st["peeked"]:
            return {
                "base": BASE_BOUNTY,
                "items": [{"label": "Explorer peek used · 0 pts eligible", "delta": -BASE_BOUNTY}],
                "total_deducted": BASE_BOUNTY,
                "floor": 0,
                "floored": False,
                "explorer_peeked": True,
                "final_bounty": 0,
            }
        items: list[dict[str, Any]] = []
        total = 0
        for aid in st["unlocked"]:
            label, cost = self._asset_label_and_cost(case, aid)
            if cost > 0:
                items.append({"label": label, "delta": -cost})
                total += cost
        if st["tavily"]:
            items.append({"label": "Tavily Dispatch", "delta": -TAVILY_UNLOCK_COST})
            total += TAVILY_UNLOCK_COST
        clue_cost = sum(50 if r[2] else 25 for r in st["revealed"])
        if clue_cost:
            n = len(st["revealed"])
            items.append({"label": f"{n} label reveal{'s' if n != 1 else ''}", "delta": -clue_cost})
            total += clue_cost
        if st["attempts"]:
            n = st["attempts"]
            items.append({"label": f"{n} wrong guess{'es' if n != 1 else ''}", "delta": -100 * n})
            total += 100 * n
        raw = BASE_BOUNTY - total
        return {
            "base": BASE_BOUNTY,
            "items": items,
            "total_deducted": total,
            "floor": BOUNTY_FLOOR,
            "floored": raw < BOUNTY_FLOOR,
            "explorer_peeked": False,
            "final_bounty": max(BOUNTY_FLOOR, raw),
        }

    def progress_view(self, case: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
        bd = self.score_breakdown(case, st)
        practice = st["known"] and not st["solved"] and not st["failed"]
        return {
            "case_id": case["id"],
            "daily": st["daily"],
            "solved": st["solved"],
            "failed": st["failed"],
            "score": st["score"],
            "best_score": st["best"],
            "attempts": st["attempts"],
            "misses_left": (DAILY_MAX_MISSES - st["attempts"]) if st["daily"] else None,
            "unlocked_assets": list(st["unlocked"]),
            "tavily_unlocked": st["tavily"],
            "revealed_count": len(st["revealed"]),
            "explorer_peeked": st["peeked"],
            "practice": practice,
            "potential_score": 0 if (st["known"] and not st["solved"]) else bd["final_bounty"],
            "score_breakdown": bd,
        }

    def _envelope(self, case_def: dict[str, Any], st: dict[str, Any], /, **extra: Any) -> dict[str, Any]:
        return {"state": sign_state(st), "progress": self.progress_view(case_def, st), **extra}

    @staticmethod
    def _answer_visible(st: dict[str, Any], mode: str) -> bool:
        return st["solved"] or st["failed"] or mode == "explorer"

    def _plate_accessible(self, case: dict[str, Any], st: dict[str, Any], asset_id: str, mode: str) -> bool:
        if self._answer_visible(st, mode):
            return True
        asset = next((a for a in case["assets"] if a["id"] == asset_id), None)
        if asset is None:
            return False
        return int(asset.get("unlock_cost", 0)) == 0 or asset_id in st["unlocked"]

    # ------------------------------------------------------------------ data & rendering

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

    def cached_languages(self, asset: dict[str, Any]) -> list[str]:
        if not asset.get("multilingual"):
            return [asset.get("language", "en")]
        langs = [asset.get("language", "en")]
        for lang in SUPPORTED_LANGUAGES:
            code = lang["code"]
            if code not in langs and self.espresso.get_cached(f"{asset['slug']}_{code}") is not None:
                langs.append(code)
        return langs

    def _render_asset(
        self,
        case: dict[str, Any],
        asset: dict[str, Any],
        daily_res: dict[str, Any],
        lang_res: dict[str, Any],
        *,
        lang: str | None = None,
        allow_live: bool = False,
    ) -> dict[str, Any]:
        """Raw (unprocessed) SVG + image for one plate. Deterministic for anonymous callers."""
        base_lang = asset.get("language", "en")
        lang = lang or base_lang
        if asset["kind"] == "lang_chart":
            return {
                "svg": render_fallback_asset_svg(case, asset, daily_res["data"], lang_res["data"], lang_unit=lang_res.get("unit")),
                "png_file": None,
                "source": "clickhouse_svg",
                "latency_ms": lang_res.get("server_ms", 0.0),
            }
        slug = asset["slug"] if lang == base_lang else f"{asset['slug']}_{lang}"
        eres = self.espresso.get_cached(slug)
        if eres is None and allow_live:
            try:
                eres = self.espresso.generate(
                    get_asset_prompt(case, asset, daily_res["data"], lang_res["data"]),
                    kind=asset["kind"],
                    labels=bool(asset.get("labels")),
                    language=lang if asset.get("multilingual") else asset.get("language"),
                    photo=bool(asset.get("photo")),
                    explicit_slug=slug,
                    allow_live=True,
                )
            except Exception:
                eres = None
        if eres is not None:
            return {"svg": eres["svg"], "png_file": eres["png_file"], "source": eres["source"], "latency_ms": eres["latency_ms"]}
        if lang != base_lang:
            raise GameError(f"No cached {lang.upper()} version of this plate.", 404)
        return {
            "svg": render_fallback_asset_svg(case, asset, daily_res["data"], lang_res["data"], lang_unit=lang_res.get("unit")),
            "png_file": None,
            "source": "fallback_svg",
            "latency_ms": 0.0,
        }

    @staticmethod
    def _clue_prefix(asset: dict[str, Any], lang: str | None) -> str:
        base_lang = asset.get("language", "en")
        return asset["id"] if (lang or base_lang) == base_lang else f"{asset['id']}-{lang}"

    def _processed_plate(
        self,
        case: dict[str, Any],
        asset: dict[str, Any],
        st: dict[str, Any],
        *,
        unlocked: bool,
        lang: str | None = None,
        allow_live: bool = False,
    ) -> dict[str, Any]:
        daily_res, lang_res = self._get_case_clickhouse_data(case, allow_live=allow_live)
        raw = self._render_asset(case, asset, daily_res, lang_res, lang=lang, allow_live=allow_live)
        revealed = {r[1] for r in st["revealed"] if r[0] == asset["id"]}
        processed = process_svg(
            raw["svg"],
            redact_keywords=case["redact_keywords"],
            prefix=self._clue_prefix(asset, lang),
            strip_metadata=not unlocked,
            redact_unrevealed=not unlocked,
            asset_kind=asset["kind"],
            revealed_clue_ids=revealed,
        )
        with self._lock:
            self._secret_clues[(case["id"], asset["id"], lang or asset.get("language", "en"))] = processed["secret_clues_map"]
        return {**raw, "processed": processed}

    def _secret_clue(self, case: dict[str, Any], asset: dict[str, Any], clue_id: str, lang: str | None) -> dict[str, Any] | None:
        key = (case["id"], asset["id"], lang or asset.get("language", "en"))
        if key not in self._secret_clues:
            self._processed_plate(case, asset, new_state(case["id"]), unlocked=False, lang=lang)
        return self._secret_clues.get(key, {}).get(clue_id)

    # ------------------------------------------------------------------ public API

    def list_cases_summary(self) -> list[dict[str, Any]]:
        out = []
        for c in CASES:
            daily_res, _ = self._get_case_clickhouse_data(c, allow_live=False)
            metrics = daily_res["metrics"]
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
                    "asset_ids": [a["id"] for a in c["assets"] if int(a.get("unlock_cost", 0)) > 0],
                    "total_assets": len(c["assets"]),
                }
            )
        return out

    def build_case_dossier(
        self,
        case_id: str,
        token: str | None = None,
        *,
        mode: str = "mystery",
        daily: str | None = None,
        allow_live: bool = False,
    ) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        st, was_reset = self.load_state(case_id, token, daily=daily)
        if mode == "explorer" and not (st["solved"] or st["failed"]):
            st["peeked"] = True
            st["known"] = True
        unlocked = self._answer_visible(st, mode)

        daily_res, lang_res = self._get_case_clickhouse_data(case, allow_live=allow_live)
        safe_daily = dict(daily_res)
        safe_lang = dict(lang_res)
        if not unlocked:
            safe_daily["sql"] = redact_sql_for_mystery(daily_res["sql"])
            safe_lang["sql"] = redact_sql_for_mystery(lang_res["sql"])

        rendered_assets = []
        for asset in case["assets"]:
            cost = int(asset.get("unlock_cost", 0))
            display_title = asset.get("solved_title", asset["title"]) if unlocked else asset["title"]
            common = {
                "id": asset["id"],
                "tab_label": asset["tab_label"],
                "kind": asset["kind"],
                "title": display_title,
                "unlock_cost": cost,
                "photo": bool(asset.get("photo")),
                "multilingual": bool(asset.get("multilingual")),
                "language": asset.get("language", "en"),
            }
            if not self._plate_accessible(case, st, asset["id"], mode):
                rendered_assets.append(
                    {
                        **common,
                        "locked": True,
                        "png_url": None,
                        "languages": [],
                        "source": "locked",
                        "latency_ms": 0.0,
                        "svg": "",
                        "viewBox": "0 0 1024 688",
                        "clues": [],
                        "stats": {"text_count": 0, "spoiler_count": 0, "path_count": 0, "group_count": 0, "size_kb": 0},
                    }
                )
                continue
            plate = self._processed_plate(case, asset, st, unlocked=unlocked, allow_live=allow_live)
            processed = plate["processed"]
            rendered_assets.append(
                {
                    **common,
                    "locked": False,
                    "png_url": self.media_url(plate["png_file"]),
                    "languages": self.cached_languages(asset),
                    "source": plate["source"],
                    "latency_ms": plate["latency_ms"],
                    "svg": processed["svg"],
                    "viewBox": processed["viewBox"],
                    "clues": processed["clues"],
                    "stats": processed["stats"],
                }
            )

        tavily_unlocked = unlocked or st["tavily"]
        if tavily_unlocked:
            tavily_report = self.tavily.search(case["tavily_query"], allow_live=allow_live, fallback_report=case["fallback_tavily"])
        else:
            tavily_report = {
                "locked": True,
                "unlock_cost": TAVILY_UNLOCK_COST,
                "teaser": f"Final master dispatch redacted until solved — or unlock early for -{TAVILY_UNLOCK_COST} pts.",
                "source_count": len(case["fallback_tavily"].get("results", [])),
            }

        lang_plate_unlocked = unlocked or ("lang_mix" in st["unlocked"])
        public_choices, _ = build_shuffled_choices(case_id, case["choices"], st["seed"])

        return self._envelope(
            case,
            st,
            state_reset=was_reset,
            case={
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
            mode=mode,
            unlocked=unlocked,
            clickhouse={
                "daily": safe_daily,
                "languages": safe_lang if lang_plate_unlocked else {**safe_lang, "data": [], "locked": True},
                "metrics": daily_res["metrics"],
            },
            assets=rendered_assets,
            tavily={"locked": not tavily_unlocked, "unlock_cost": TAVILY_UNLOCK_COST, "report": tavily_report},
        )

    def unlock_evidence_plate(self, case_id: str, token: str | None, asset_id: str) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        st, _ = self.load_state(case_id, token)
        valid = {a["id"] for a in case["assets"]} | {"tavily"}
        if asset_id not in valid:
            raise GameError(f"Unknown evidence plate '{asset_id}'.", 400)
        if asset_id == "tavily":
            st["tavily"] = True
        elif asset_id not in st["unlocked"]:
            st["unlocked"].append(asset_id)
        return self._envelope(case, st)

    def record_clue_reveal(
        self, case_id: str, token: str | None, asset_id: str, clue_id: str, lang: str | None = None
    ) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        st, _ = self.load_state(case_id, token)
        asset = next((a for a in case["assets"] if a["id"] == asset_id), None)
        if asset is None:
            raise GameError(f"Unknown evidence plate '{asset_id}'.", 400)
        if not self._plate_accessible(case, st, asset_id, "mystery"):
            raise GameError("Unlock this evidence plate before revealing its labels.", 403)
        secret = self._secret_clue(case, asset, clue_id, lang)
        if secret is None:
            raise GameError("Unknown clue.", 404)
        if not any(r[0] == asset_id and r[1] == clue_id for r in st["revealed"]):
            st["revealed"].append([asset_id, clue_id, 1 if secret["spoiler"] else 0])
        return self._envelope(
            case, st, ok=True, asset_id=asset_id, clue_id=clue_id, clue_text=secret["text"], spoiler=bool(secret["spoiler"])
        )

    def submit_guess(self, case_id: str, token: str | None, guess_text: str = "", choice_id: str | None = None) -> dict[str, Any]:
        case = CASES_BY_ID[case_id]
        st, _ = self.load_state(case_id, token)
        if st["solved"] or st["failed"]:
            raise GameError("This case is already closed. Reset it to replay.", 409)
        public_choices, correct_choice_id = build_shuffled_choices(case_id, case["choices"], st["seed"])
        res = evaluate_guess(
            case,
            guess_text=guess_text,
            choice_id=choice_id,
            correct_choice_id=correct_choice_id,
            public_choices=public_choices,
        )
        out: dict[str, Any] = {k: res[k] for k in ("correct", "counted", "method", "confidence", "feedback")}
        if res["correct"]:
            first_solve = not st["known"]
            awarded = self.score_breakdown(case, st)["final_bounty"] if first_solve else 0
            st.update(solved=True, known=True, score=awarded, best=max(st["best"], awarded))
            out.update(
                score_awarded=awarded,
                first_solve=first_solve,
                answer_label=case["answer_label"],
                explanation=case["explanation"],
                tavily_report=self.tavily.search(case["tavily_query"], allow_live=False, fallback_report=case["fallback_tavily"]),
            )
        else:
            if res["counted"]:
                st["attempts"] += 1
                if st["daily"] and st["attempts"] >= DAILY_MAX_MISSES:
                    st.update(failed=True, known=True, score=0)
                    out.update(answer_label=case["answer_label"], explanation=case["explanation"])
            out.update(score_awarded=0, first_solve=False)
        return self._envelope(case, st, **out)

    def reset_case(self, case_id: str, token: str | None) -> dict[str, Any]:
        """Reshuffle and replay. The answer stays 'known' (peek/solve), so replays award no points."""
        case = CASES_BY_ID[case_id]
        st, _ = self.load_state(case_id, token)
        if st["daily"]:
            raise GameError("Daily cases cannot be reset; come back tomorrow.", 409)
        fresh = new_state(case_id, seed=st["seed"] + 1)
        fresh.update(best=st["best"], known=st["known"], peeked=st["peeked"] and not st["solved"])
        return self._envelope(case, fresh)

    def relabel_visual(
        self,
        *,
        case_id: str,
        asset_id: str,
        language: str,
        token: str | None,
        mode: str = "mystery",
        allow_live: bool = False,
    ) -> dict[str, Any]:
        """Swap a multilingual X-Ray plate to another language (cached languages only unless admin)."""
        case = CASES_BY_ID.get(case_id or "")
        if case is None:
            raise GameError("Unknown case.", 404)
        asset = next((a for a in case["assets"] if a["id"] == asset_id), None)
        if asset is None or not asset.get("multilingual"):
            raise GameError("This plate has no language variants.", 400)
        lang = (language or "").strip()
        if lang not in {l["code"] for l in SUPPORTED_LANGUAGES}:
            raise GameError("Unsupported language.", 400)
        if not allow_live and lang not in self.cached_languages(asset):
            raise GameError(f"No cached {lang.upper()} version of this plate on the public demo.", 404)
        st, _ = self.load_state(case_id, token)
        if mode == "explorer" and not (st["solved"] or st["failed"]):
            st["peeked"] = True
            st["known"] = True
        unlocked = self._answer_visible(st, mode)
        if not self._plate_accessible(case, st, asset_id, mode):
            raise GameError("Unlock this evidence plate first.", 403)
        plate = self._processed_plate(case, asset, st, unlocked=unlocked, lang=lang, allow_live=allow_live)
        processed = plate["processed"]
        title = asset.get("solved_title", asset["title"]) if unlocked else asset["title"]
        return self._envelope(
            case,
            st,
            language=lang,
            title=f"{title} ({lang.upper()})",
            source=plate["source"],
            latency_ms=plate["latency_ms"],
            png_url=self.media_url(plate["png_file"]),
            photo=True,
            svg=processed["svg"],
            viewBox=processed["viewBox"],
            clues=processed["clues"],
            stats=processed["stats"],
        )

    def run_free_explore(
        self,
        *,
        topic: str,
        year: int = 2024,
        language: str = "en",
        allow_paid: bool = False,
    ) -> dict[str, Any]:
        """Free Explore: live ClickHouse (free) for everyone; Espresso/Tavily live only for admins."""
        wiki_path = normalize_wiki_path(topic)
        if not wiki_path or len(wiki_path) > 200:
            raise GameError("Please provide a Wikipedia topic to investigate.", 400)
        if language not in {l["code"] for l in SUPPORTED_LANGUAGES}:
            language = "en"
        human_topic = wiki_path.replace("_", " ")
        year_int = max(2016, min(2026, int(year)))

        ch_res = self.ch.find_topic_spike(wiki_path, year_int, allow_live=True)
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

        peak_day = metrics["peak_day"]
        window_series = metrics["window_series"] or ch_res["data"][:25]

        tavily_query = f"{human_topic} {peak_day} news why trending spike"
        tavily_report = self.tavily.search(
            tavily_query,
            allow_live=allow_paid,
            fallback_report={
                "query": tavily_query,
                "answer": (
                    f"ClickHouse measured a {metrics['spike_multiplier']}× attention surge for '{human_topic}' peaking "
                    f"on {peak_day} ({metrics['peak_views']:,} en.wikipedia daily views vs {metrics['median_views']:,} "
                    "baseline median). Live web search is disabled on the public demo, so no news context is attached."
                ),
                "results": [
                    {
                        "title": f"{human_topic} — Wikipedia",
                        "url": f"https://en.wikipedia.org/wiki/{urllib.parse.quote(wiki_path)}",
                        "content": "Open the article and its revision history to investigate further.",
                    }
                ],
            },
        )

        chart_title = f"en.wikipedia Daily Views — {human_topic} ({year_int} Spike)"
        chart_prompt = build_line_chart_prompt(chart_title, window_series)
        try:
            chart_eres = self.espresso.generate(chart_prompt, kind="chart", allow_live=allow_paid)
        except Exception:
            chart_eres = None
        chart_proc = process_svg(
            chart_eres["svg"] if chart_eres else render_fallback_line_chart(chart_title, window_series),
            redact_keywords=[human_topic],
            prefix="exp_chart",
        )
        assets = [
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "title": chart_title,
                "photo": False,
                "png_url": None,
                "multilingual": False,
                "language": "en",
                "source": chart_eres["source"] if chart_eres else "clickhouse_svg",
                "latency_ms": chart_eres["latency_ms"] if chart_eres else 0.0,
                "svg": chart_proc["svg"],
                "viewBox": chart_proc["viewBox"],
                "clues": chart_proc["clues"],
                "stats": chart_proc["stats"],
            }
        ]

        try:
            xray_eres = self.espresso.generate(
                human_topic, kind="drawing", labels=True, language=language, photo=True, allow_live=allow_paid
            )
        except Exception:
            xray_eres = None
        if xray_eres is not None:
            xray_title = f"X-Ray Visual — {human_topic} ({language.upper()})"
            xray_proc = process_svg(xray_eres["svg"], redact_keywords=[human_topic], prefix="exp_xray")
            assets.append(
                {
                    "id": "xray",
                    "tab_label": f"X-Ray ({language.upper()})",
                    "kind": "drawing",
                    "title": xray_title,
                    "photo": True,
                    "png_url": self.media_url(xray_eres["png_file"]),
                    "multilingual": False,
                    "language": language,
                    "source": xray_eres["source"],
                    "latency_ms": xray_eres["latency_ms"],
                    "svg": xray_proc["svg"],
                    "viewBox": xray_proc["viewBox"],
                    "clues": xray_proc["clues"],
                    "stats": xray_proc["stats"],
                }
            )

        return {
            "found": True,
            "topic": human_topic,
            "wiki_path": wiki_path,
            "year": year_int,
            "language": language,
            "paid_apis_live": allow_paid,
            "notice": None
            if allow_paid
            else "Public demo: ClickHouse runs live; F13 Espresso and Tavily are served from cache only, "
            "so uncached topics get a locally rendered chart and no X-Ray or news report.",
            "clickhouse": {"daily": ch_res, "metrics": metrics},
            "tavily": tavily_report,
            "assets": assets,
        }


def make_handler(state: AppState) -> type[BaseHTTPRequestHandler]:
    limiter = RateLimiter()

    class DataDetectiveHandler(BaseHTTPRequestHandler):
        server_version = "DataDetective/4.0"

        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("QUIET_LOGS") == "1":
                return
            super().log_message(format, *args)

        # ---------------------------------------------------------- response helpers

        def _send_bytes(self, data: bytes, ctype: str, status: int = 200, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, payload: Any, status: int = 200, extra: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8", status, {"Cache-Control": "no-store", **(extra or {})})

        def _send_file(self, path: Path, content_type: str | None = None, cache: str = "no-cache") -> None:
            if not path.is_file():
                self._send_json({"error": "Not found"}, status=404)
                return
            data = path.read_bytes()
            ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
                ctype = f"{ctype}; charset=utf-8"
            self._send_bytes(data, ctype, 200, {"Cache-Control": cache})

        def _send_from_dir(self, base: Path, rel: str) -> None:
            target = (base / rel).resolve()
            if not target.is_relative_to(base.resolve()):
                self._send_json({"error": "Forbidden"}, status=403)
                return
            self._send_file(target)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 64_000:
                raise ValueError("Body too large")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return data

        def _client_ip(self) -> str:
            for header in ("X-Real-IP", "X-Forwarded-For"):
                val = self.headers.get(header)
                if val:
                    return val.split(",")[0].strip()
            return self.client_address[0] if self.client_address else "unknown"

        def _rate_limited(self, bucket: str) -> bool:
            capacity, per = RATE_LIMITS[bucket]
            ok, retry = limiter.allow(bucket, self._client_ip(), capacity, per)
            if not ok:
                self._send_json(
                    {"error": "Too many requests — slow down, detective.", "retry_after": retry},
                    status=429,
                    extra={"Retry-After": str(retry)},
                )
            return not ok

        def _is_admin(self) -> bool:
            return state.is_admin(self.headers.get("X-Admin-Token"))

        def _guard(self, fn) -> None:
            try:
                fn()
            except GameError as exc:
                self._send_json({"error": str(exc)}, status=exc.status)
            except (ValueError, KeyError, TypeError) as exc:
                self._send_json({"error": f"Bad request: {exc}"}, status=400)
            except Exception as exc:  # pragma: no cover - defensive
                self._send_json({"error": f"Server error: {exc}"}, status=500)

        # ---------------------------------------------------------- GET

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self._send_file(STATIC_DIR / "index.html", "text/html")
                return
            if path.startswith("/static/"):
                self._send_from_dir(STATIC_DIR, path[len("/static/") :])
                return
            if path in ("/favicon.svg", "/og-image.png", "/robots.txt"):
                self._send_file(PUBLIC_DIR / path.lstrip("/"), cache="public, max-age=86400")
                return
            if path.startswith("/media/") and path.endswith(".png"):
                mid = path[len("/media/") : -len(".png")]
                target = state.resolve_media(mid) if re.fullmatch(r"[A-Za-z0-9_-]{10,40}", mid) else None
                if target is None:
                    self._send_json({"error": "Not found"}, status=404)
                    return
                self._send_file(target, "image/png", cache="public, max-age=86400")
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "status": "ok",
                        "service": "data-detective",
                        "dataset": "wiki.wikistat (649.5B rows)",
                        "paid_apis": "admin-only (anonymous requests are served from cache)",
                        "clickhouse": state.ch.get_cache_stats(),
                        "espresso": {k: v for k, v in state.espresso.get_cache_stats().items() if k != "api_configured"},
                        "tavily": {k: v for k, v in state.tavily.get_cache_stats().items() if k != "api_configured"},
                    }
                )
                return
            if path == "/api/languages":
                self._send_json({"languages": SUPPORTED_LANGUAGES, "total_supported_by_espresso": 55})
                return
            if path == "/api/cases":
                self._guard(lambda: self._send_json({"cases": state.list_cases_summary()}))
                return
            if path == "/api/daily-case":
                # Deterministic by UTC date. Any refresh/force flags are ignored (nothing to refresh).
                today = datetime.now(timezone.utc).date()
                pick = daily_pick(today)
                case = CASES_BY_ID[pick["case_id"]]
                self._send_json(
                    {
                        "date": pick["date"],
                        "number": pick["number"],
                        "case_id": pick["case_id"],
                        "case_number": case["number"],
                        "max_misses": DAILY_MAX_MISSES,
                        "share_url": PUBLIC_URL,
                    }
                )
                return
            if path.startswith("/api/cases/"):
                case_id = path[len("/api/cases/") :].strip("/")
                if case_id not in CASES_BY_ID:
                    self._send_json({"error": f"Unknown case '{case_id}'"}, status=404)
                    return
                if self._rate_limited("game"):
                    return
                mode = (qs.get("mode", ["mystery"])[0] or "mystery").lower()
                if mode not in ("mystery", "explorer"):
                    mode = "mystery"
                daily = qs.get("daily", [None])[0]
                allow_live = self._is_admin() and qs.get("live", ["0"])[0] in ("1", "true", "yes")

                def run() -> None:
                    if daily is not None:
                        today = datetime.now(timezone.utc).date().isoformat()
                        if daily != today:
                            raise GameError("Daily case has rolled over — reload for today's case.", 409)
                    self._send_json(
                        state.build_case_dossier(
                            case_id, self.headers.get("X-DD-State"), mode=mode, daily=daily, allow_live=allow_live
                        )
                    )

                self._guard(run)
                return

            self._send_json({"error": f"Unknown endpoint {path}"}, status=HTTPStatus.NOT_FOUND)

        # ---------------------------------------------------------- POST

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON body: {exc}"}, status=400)
                return
            token = body.get("state") if isinstance(body.get("state"), str) else None

            if path.startswith("/api/cases/"):
                parts = [p for p in path[len("/api/cases/") :].split("/") if p]
                if len(parts) != 2 or parts[0] not in CASES_BY_ID:
                    self._send_json({"error": "Invalid case action"}, status=404)
                    return
                if self._rate_limited("game"):
                    return
                case_id, action = parts
                actions = {
                    "unlock": lambda: state.unlock_evidence_plate(case_id, token, str(body.get("asset_id", "")).strip()),
                    "clue": lambda: state.record_clue_reveal(
                        case_id,
                        token,
                        str(body.get("asset_id", "chart")),
                        str(body.get("clue_id", "")),
                        str(body["language"]) if body.get("language") else None,
                    ),
                    "guess": lambda: state.submit_guess(
                        case_id,
                        token,
                        guess_text=str(body.get("guess", ""))[:200],
                        choice_id=str(body["choice_id"]) if body.get("choice_id") else None,
                    ),
                    "reset": lambda: state.reset_case(case_id, token),
                }
                if action not in actions:
                    self._send_json({"error": "Invalid case action"}, status=404)
                    return
                self._guard(lambda: self._send_json(actions[action]()))
                return

            if path == "/api/espresso/relabel":
                if self._rate_limited("relabel"):
                    return
                self._guard(
                    lambda: self._send_json(
                        state.relabel_visual(
                            case_id=str(body.get("case_id", "")),
                            asset_id=str(body.get("asset_id", "")),
                            language=str(body.get("language", "en")),
                            token=token,
                            mode=str(body.get("mode", "mystery")),
                            allow_live=self._is_admin() and bool(body.get("allow_live", False)),
                        )
                    )
                )
                return

            if path == "/api/explore":
                if self._rate_limited("explore"):
                    return
                self._guard(
                    lambda: self._send_json(
                        state.run_free_explore(
                            topic=str(body.get("topic", ""))[:200],
                            year=int(body.get("year", 2024)),
                            language=str(body.get("language", "en")),
                            allow_paid=self._is_admin(),
                        )
                    )
                )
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
