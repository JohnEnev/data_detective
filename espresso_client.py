"""F13 Espresso API client with strict mode-parameter gating, 429 retry, and disk/SQLite caching."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clickhouse_client import load_env_files

ESPRESSO_URL = "https://ls-espresso-openai-yezmxbhcwq-ew.a.run.app/v1/chat/completions"

# Complete list of all 55 F13 Espresso-supported language codes
SUPPORTED_LANGUAGES: list[dict[str, str]] = [
    {"code": "en", "name": "English", "native": "English"},
    {"code": "fr", "name": "French", "native": "Français"},
    {"code": "de", "name": "German", "native": "Deutsch"},
    {"code": "es", "name": "Spanish", "native": "Español"},
    {"code": "it", "name": "Italian", "native": "Italiano"},
    {"code": "pt-PT", "name": "Portuguese (Portugal)", "native": "Português (PT)"},
    {"code": "pt-BR", "name": "Portuguese (Brazil)", "native": "Português (BR)"},
    {"code": "nl", "name": "Dutch", "native": "Nederlands"},
    {"code": "ca", "name": "Catalan", "native": "Català"},
    {"code": "eu", "name": "Basque", "native": "Euskara"},
    {"code": "gl", "name": "Galician", "native": "Galego"},
    {"code": "cy", "name": "Welsh", "native": "Cymraeg"},
    {"code": "ga", "name": "Irish", "native": "Gaeilge"},
    {"code": "mt", "name": "Maltese", "native": "Malti"},
    {"code": "sv", "name": "Swedish", "native": "Svenska"},
    {"code": "da", "name": "Danish", "native": "Dansk"},
    {"code": "nb", "name": "Norwegian Bokmål", "native": "Norsk bokmål"},
    {"code": "fi", "name": "Finnish", "native": "Suomi"},
    {"code": "is", "name": "Icelandic", "native": "Íslenska"},
    {"code": "pl", "name": "Polish", "native": "Polski"},
    {"code": "cs", "name": "Czech", "native": "Čeština"},
    {"code": "sk", "name": "Slovak", "native": "Slovenčina"},
    {"code": "hu", "name": "Hungarian", "native": "Magyar"},
    {"code": "sl", "name": "Slovenian", "native": "Slovenščina"},
    {"code": "hr", "name": "Croatian", "native": "Hrvatski"},
    {"code": "ro", "name": "Romanian", "native": "Română"},
    {"code": "et", "name": "Estonian", "native": "Eesti"},
    {"code": "lv", "name": "Latvian", "native": "Latviešu"},
    {"code": "lt", "name": "Lithuanian", "native": "Lietuvių"},
    {"code": "bg", "name": "Bulgarian", "native": "Български"},
    {"code": "sr", "name": "Serbian (Cyrillic)", "native": "Српски"},
    {"code": "sr-Latn", "name": "Serbian (Latin)", "native": "Srpski"},
    {"code": "bs", "name": "Bosnian", "native": "Bosanski"},
    {"code": "mk", "name": "Macedonian", "native": "Македонски"},
    {"code": "sq", "name": "Albanian", "native": "Shqip"},
    {"code": "el", "name": "Greek", "native": "Ελληνικά"},
    {"code": "tr", "name": "Turkish", "native": "Türkçe"},
    {"code": "uk", "name": "Ukrainian", "native": "Українська"},
    {"code": "ru", "name": "Russian", "native": "Русский"},
    {"code": "be", "name": "Belarusian", "native": "Беларуская"},
    {"code": "zh-Hans", "name": "Chinese (Simplified)", "native": "简体中文"},
    {"code": "zh-Hant", "name": "Chinese (Traditional)", "native": "繁體中文"},
    {"code": "ja", "name": "Japanese", "native": "日本語"},
    {"code": "ko", "name": "Korean", "native": "한국어"},
    {"code": "id", "name": "Indonesian", "native": "Bahasa Indonesia"},
    {"code": "ms", "name": "Malay", "native": "Bahasa Melayu"},
    {"code": "fil", "name": "Filipino", "native": "Filipino"},
    {"code": "vi", "name": "Vietnamese", "native": "Tiếng Việt"},
    {"code": "th", "name": "Thai", "native": "ไทย"},
    {"code": "hi", "name": "Hindi", "native": "हिन्दी"},
    {"code": "bn", "name": "Bengali", "native": "বাংলা"},
    {"code": "ar", "name": "Arabic", "native": "العربية"},
    {"code": "fa", "name": "Persian", "native": "فارسی"},
    {"code": "ur", "name": "Urdu", "native": "اردو"},
    {"code": "he", "name": "Hebrew", "native": "עברית"},
]

SUPPORTED_LANGUAGE_CODES = {lang["code"] for lang in SUPPORTED_LANGUAGES}
VALID_KINDS = {"chart", "map", "timeline", "diagram", "drawing"}


def build_espresso_payload(
    prompt: str,
    *,
    kind: str = "chart",
    labels: bool = False,
    language: str | None = None,
    photo: bool = False,
) -> dict[str, Any]:
    """
    Build a strictly valid Espresso request payload per F13 docs:
    - 'drawing': supports photo=True AND labels=True + language=<code>
    - 'diagram': supports photo=True ONLY (never labels/language)
    - 'chart', 'map', 'timeline': omit labels, language, photo completely!
    """
    norm_kind = kind if kind in VALID_KINDS else "chart"
    payload: dict[str, Any] = {
        "model": "espresso",
        "messages": [{"role": "user", "content": prompt.strip()}],
    }

    if norm_kind == "drawing":
        if photo:
            payload["photo"] = True
        if labels:
            payload["labels"] = True
            lang = language if (language in SUPPORTED_LANGUAGE_CODES) else "en"
            payload["language"] = lang
    elif norm_kind == "diagram":
        if photo:
            payload["photo"] = True
    return payload


def _downsample_points(points: list[dict[str, Any]], max_points: int = 12) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    peak_idx = max(range(len(points)), key=lambda i: int(points[i].get("views", 0)))
    step = (len(points) - 1) / (max_points - 1)
    indices = {int(round(i * step)) for i in range(max_points)}
    indices.add(peak_idx)
    indices.add(0)
    indices.add(len(points) - 1)
    return [points[i] for i in sorted(indices)]


def build_line_chart_prompt(
    title: str,
    series: list[dict[str, Any]],
    *,
    y_label: str = "en.wikipedia daily views",
) -> str:
    """Create a clean Espresso line-chart prompt grounded in exact ClickHouse en.wikipedia daily views."""
    sampled = _downsample_points(series, max_points=12)
    pairs = []
    for row in sampled:
        day = str(row.get("day", ""))[5:]
        views = int(row.get("views", 0))
        pairs.append(f"{day}: {views:,}")
    data_str = "; ".join(pairs)
    return (
        f"Line chart titled '{title}' showing {y_label} over time. "
        f"Plot these exact daily values: {data_str}. "
        "Highlight the highest spike point with a clear callout showing the date and exact view count. "
        "Clean editorial newspaper infographic style with crisp legible labels."
    )


def build_bar_chart_prompt(
    title: str,
    items: list[dict[str, Any]],
    *,
    label_key: str = "project",
    value_key: str = "views",
    unit: str = "3-day peak window views across 8 Wikipedia editions",
) -> str:
    """Create a clean Espresso bar-chart prompt with explicit language/value data."""
    pairs = []
    for row in items[:8]:
        lbl = str(row.get(label_key, ""))
        val = int(row.get(value_key, 0))
        pairs.append(f"{lbl}: {val:,}")
    data_str = "; ".join(pairs)
    return (
        f"Horizontal bar chart titled '{title}' comparing {unit}. "
        f"Plot these exact values: {data_str}. "
        "Clean modern editorial data visualization style with clear value labels."
    )


def build_timeline_prompt(title: str, events: list[tuple[str, str]]) -> str:
    """Create a clean Espresso timeline prompt with concrete dated milestones."""
    joined = "; ".join(f"{when} - {what}" for when, what in events)
    return (
        f"Horizontal timeline titled '{title}' with these milestones: {joined}. "
        "Clean editorial museum infographic style with crisp readable labels."
    )


class EspressoClient:
    def __init__(self, db_path: Path, assets_dir: Path, base_dir: Path | None = None) -> None:
        load_env_files(base_dir)
        self.db_path = Path(db_path)
        self.assets_dir = Path(assets_dir)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.api_key = os.environ.get("ESPRESSO_API_KEY", "").strip()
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
                CREATE TABLE IF NOT EXISTS espresso_cache (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    language TEXT,
                    photo INTEGER NOT NULL,
                    svg_file TEXT NOT NULL,
                    png_file TEXT,
                    latency_ms REAL NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def make_cache_key(
        self,
        prompt: str,
        *,
        kind: str = "chart",
        labels: bool = False,
        language: str | None = None,
        photo: bool = False,
        explicit_slug: str | None = None,
    ) -> str:
        if explicit_slug:
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in explicit_slug)
            return safe[:80]
        payload = build_espresso_payload(prompt, kind=kind, labels=labels, language=language, photo=photo)
        blob = json.dumps({"kind": kind, "payload": payload}, sort_keys=True)
        digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
        return f"{kind}_{digest}"

    def get_cached(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM espresso_cache WHERE cache_key = ?", (cache_key,)).fetchone()
        if not row:
            return None
        svg_path = self.assets_dir / row["svg_file"]
        if not svg_path.exists():
            return None
        png_file = row["png_file"]
        if png_file and not (self.assets_dir / png_file).exists():
            png_file = None
        return {
            "cache_key": cache_key,
            "kind": row["kind"],
            "prompt": row["prompt"],
            "language": row["language"],
            "photo": bool(row["photo"]),
            "svg": svg_path.read_text(encoding="utf-8"),
            "svg_file": row["svg_file"],
            "png_file": png_file,
            "png_url": f"/assets/{png_file}" if png_file else None,
            "latency_ms": row["latency_ms"],
            "source": "espresso_cache",
            "created_at": row["created_at"],
        }

    def generate(
        self,
        prompt: str,
        *,
        kind: str = "chart",
        labels: bool = False,
        language: str | None = None,
        photo: bool = False,
        explicit_slug: str | None = None,
        allow_live: bool = True,
        force_refresh: bool = False,
        timeout: int = 300,
    ) -> dict[str, Any] | None:
        cache_key = self.make_cache_key(
            prompt,
            kind=kind,
            labels=labels,
            language=language,
            photo=photo,
            explicit_slug=explicit_slug,
        )

        if not force_refresh:
            cached = self.get_cached(cache_key)
            if cached is not None:
                return cached

        if not allow_live or not self.api_key:
            return None

        payload = build_espresso_payload(prompt, kind=kind, labels=labels, language=language, photo=photo)
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        last_err: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(ESPRESSO_URL, data=data, headers=headers, method="POST")
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                svg = body.get("choices", [{}])[0].get("message", {}).get("content", "")
                if not svg or "<svg" not in svg:
                    raise RuntimeError("Espresso response did not contain SVG content")

                svg_file = f"{cache_key}.svg"
                (self.assets_dir / svg_file).write_text(svg, encoding="utf-8")

                png_file = None
                gen_img = body.get("generated_image")
                if isinstance(gen_img, dict) and isinstance(gen_img.get("image"), dict):
                    b64 = gen_img["image"].get("b64_json")
                    if b64:
                        png_file = f"{cache_key}.png"
                        (self.assets_dir / png_file).write_bytes(base64.b64decode(b64))

                now = datetime.now(timezone.utc).isoformat()
                eff_lang = payload.get("language")
                eff_photo = 1 if payload.get("photo") else 0
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO espresso_cache
                        (cache_key, kind, prompt, language, photo, svg_file, png_file, latency_ms, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (cache_key, kind, prompt, eff_lang, eff_photo, svg_file, png_file, latency_ms, now),
                    )

                return {
                    "cache_key": cache_key,
                    "kind": kind,
                    "prompt": prompt,
                    "language": eff_lang,
                    "photo": bool(eff_photo),
                    "svg": svg,
                    "svg_file": svg_file,
                    "png_file": png_file,
                    "png_url": f"/assets/{png_file}" if png_file else None,
                    "latency_ms": latency_ms,
                    "source": "espresso_live",
                    "created_at": now,
                }
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                if e.code == 429 and attempt < 3:
                    retry_after = e.headers.get("Retry-After")
                    try:
                        sleep_s = max(1.0, float(retry_after)) if retry_after else 2.0
                    except ValueError:
                        sleep_s = 2.0
                    time.sleep(sleep_s)
                    last_err = RuntimeError(f"HTTP 429 rate limited: {raw[:200]}")
                    continue
                raise RuntimeError(f"Espresso HTTP {e.code}: {raw[:300]}") from e
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(2.0)
                    continue
                raise RuntimeError(f"Espresso request failed: {exc}") from exc

        raise RuntimeError(f"Espresso failed after retries: {last_err}")

    def get_cache_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM espresso_cache").fetchone()["n"]
            photos = conn.execute("SELECT COUNT(*) AS n FROM espresso_cache WHERE photo = 1 AND png_file IS NOT NULL").fetchone()["n"]
        return {
            "cached_svgs": int(total),
            "cached_xray_pngs": int(photos),
            "api_configured": bool(self.api_key),
        }
