"""Tavily live web search client for Field Reports explaining Wikipedia attention spikes."""

from __future__ import annotations

import contextlib
import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clickhouse_client import load_env_files

TAVILY_URL = "https://api.tavily.com/search"

HTML_TAG_RE = re.compile(r"<[^>]+>")
HTML_TRUNCATED_TAG_RE = re.compile(r"<[A-Za-z/!][^>]*$")
MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
MD_PREFIX_RE = re.compile(r"(?m)^\s*(?:#{1,6}|>+|\*+|\-+)\s*")


def clean_tavily_text(raw: str, max_len: int | None = None) -> str:
    """Strip raw HTML tags, truncated tags, entities, and noisy markdown artifacts from Tavily snippets."""
    text = str(raw or "")
    # Unescape twice to catch double-escaped HTML like &amp;lt;img...
    text = html.unescape(html.unescape(text))
    text = MD_IMG_RE.sub(" ", text)
    text = MD_LINK_RE.sub(r"\1", text)
    text = HTML_TAG_RE.sub(" ", text)
    text = HTML_TRUNCATED_TAG_RE.sub(" ", text)
    text = MD_PREFIX_RE.sub("", text)
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def sanitize_tavily_report(report: dict[str, Any]) -> dict[str, Any]:
    out = dict(report)
    if "answer" in out:
        out["answer"] = clean_tavily_text(out.get("answer", ""))
    cleaned_results = []
    for r in out.get("results") or []:
        cleaned_results.append(
            {
                "title": clean_tavily_text(r.get("title", "Field Dispatch"), max_len=140),
                "url": str(r.get("url", "")).strip(),
                "content": clean_tavily_text(r.get("content", ""), max_len=280),
            }
        )
    out["results"] = cleaned_results
    return out


class TavilyClient:
    def __init__(self, db_path: Path, base_dir: Path | None = None) -> None:
        load_env_files(base_dir)
        self.db_path = Path(db_path)
        self.api_key = os.environ.get("TAVILY_API_KEY", "").strip()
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
                CREATE TABLE IF NOT EXISTS tavily_cache (
                    cache_key TEXT PRIMARY KEY,
                    query TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    elapsed_ms REAL NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def _cache_key(self, query: str) -> str:
        norm = " ".join(query.lower().split())
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]

    def get_cached(self, query: str) -> dict[str, Any] | None:
        key = self._cache_key(query)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tavily_cache WHERE cache_key = ?", (key,)).fetchone()
        if not row:
            return None
        payload = sanitize_tavily_report(json.loads(row["response_json"]))
        payload["source"] = "tavily_cache"
        payload["elapsed_ms"] = row["elapsed_ms"]
        return payload

    def search(
        self,
        query: str,
        *,
        allow_live: bool = True,
        force_refresh: bool = False,
        fallback_report: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        clean_q = " ".join((query or "").split())
        if not force_refresh:
            cached = self.get_cached(clean_q)
            if cached is not None:
                return cached

        if not allow_live or not self.api_key:
            if fallback_report:
                out = sanitize_tavily_report(fallback_report)
                out.setdefault("query", clean_q)
                out["source"] = "dossier_archive"
                return out
            return {
                "query": clean_q,
                "answer": "Live web field report unavailable offline. Enable live mode with TAVILY_API_KEY to fetch breaking context.",
                "results": [],
                "source": "offline_fallback",
            }

        body = json.dumps(
            {
                "api_key": self.api_key,
                "query": clean_q,
                "search_depth": "basic",
                "include_answer": True,
                "max_results": 4,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            TAVILY_URL,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            normalized = sanitize_tavily_report(
                {
                    "query": clean_q,
                    "answer": raw.get("answer") or "",
                    "results": (raw.get("results") or [])[:4],
                    "elapsed_ms": elapsed_ms,
                    "source": "tavily_live",
                }
            )
            now = datetime.now(timezone.utc).isoformat()
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tavily_cache (cache_key, query, response_json, elapsed_ms, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (self._cache_key(clean_q), clean_q, json.dumps(normalized), elapsed_ms, now),
                )
            return normalized
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            if fallback_report:
                out = sanitize_tavily_report(fallback_report)
                out.setdefault("query", clean_q)
                out["source"] = "dossier_archive"
                out["error"] = str(exc)
                return out
            return {
                "query": clean_q,
                "answer": f"Could not reach Tavily live search ({exc}).",
                "results": [],
                "source": "error",
            }

    def get_cache_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM tavily_cache").fetchone()["n"]
        return {
            "cached_reports": int(total),
            "api_configured": bool(self.api_key),
        }
