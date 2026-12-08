"""Stateless, HMAC-signed per-player game state.

The server never stores player progress. Each case's progress lives in a small signed
token ("<base64url json>.<base64url hmac>") that the browser keeps in localStorage and
sends back with every game request. The payload is readable (nothing secret is in it:
unlocked plate ids, revealed clue ids, attempts, score) but cannot be forged or edited
without DD_STATE_SECRET, so a player cannot mark plates unlocked or a case solved
without going through the API.

Known limitation (documented in README): tokens can be *replayed*. Keeping an older
token and re-sending it rolls a case back to that earlier state. Scores are local to
each browser, so this only lets a player inflate their own score.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
from typing import Any

STATE_VERSION = 1
MAX_TOKEN_LEN = 16_000
_EPHEMERAL_SECRET: bytes | None = None


def _secret() -> bytes:
    global _EPHEMERAL_SECRET
    env = os.environ.get("DD_STATE_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    if _EPHEMERAL_SECRET is None:
        _EPHEMERAL_SECRET = secrets.token_bytes(32)
        print(
            "[data-detective] WARNING: DD_STATE_SECRET is not set; using a random per-process secret. "
            "Player tokens and media URLs will stop validating after a restart / cold start.",
            file=sys.stderr,
        )
    return _EPHEMERAL_SECRET


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(purpose: str, body: str) -> bytes:
    return hmac.new(_secret(), f"{purpose}:{body}".encode("utf-8"), hashlib.sha256).digest()


def new_state(case_id: str, *, daily: str | None = None, seed: int = 0) -> dict[str, Any]:
    return {
        "v": STATE_VERSION,
        "case": case_id,
        "daily": daily,
        "seed": int(seed),
        "unlocked": ["chart"],
        "tavily": False,
        "revealed": [],  # [[asset_id, clue_id, spoiler(0/1)], ...]
        "attempts": 0,
        "solved": False,
        "failed": False,
        "score": 0,
        "best": 0,
        "peeked": False,
        # True once the player has seen the answer (solved, failed or Explorer peek).
        # Replays after that are practice: no points, no streak.
        "known": False,
    }


def sign_state(state: dict[str, Any]) -> str:
    body = _b64e(json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{body}.{_b64e(_mac('state', body)[:18])}"


def _coerce(raw: dict[str, Any], case_id: str) -> dict[str, Any] | None:
    base = new_state(case_id)
    if raw.get("v") != STATE_VERSION or raw.get("case") != case_id:
        return None
    out = dict(base)
    out["daily"] = raw.get("daily") if isinstance(raw.get("daily"), str) else None
    for key in ("seed", "attempts", "score", "best"):
        try:
            out[key] = max(0, int(raw.get(key, 0)))
        except (TypeError, ValueError):
            return None
    for key in ("tavily", "solved", "failed", "peeked", "known"):
        out[key] = bool(raw.get(key, False))
    unlocked = raw.get("unlocked", ["chart"])
    if not isinstance(unlocked, list):
        return None
    out["unlocked"] = [str(x) for x in unlocked][:16]
    if "chart" not in out["unlocked"]:
        out["unlocked"].insert(0, "chart")
    revealed = raw.get("revealed", [])
    if not isinstance(revealed, list):
        return None
    clean_rev = []
    for item in revealed[:400]:
        if isinstance(item, list) and len(item) == 3:
            clean_rev.append([str(item[0]), str(item[1]), 1 if item[2] else 0])
    out["revealed"] = clean_rev
    return out


def verify_state(token: str | None, case_id: str) -> dict[str, Any] | None:
    """Return the decoded state if the token is authentic and belongs to case_id, else None."""
    if not token or not isinstance(token, str) or len(token) > MAX_TOKEN_LEN or "." not in token:
        return None
    body, _, sig = token.rpartition(".")
    try:
        expected = _b64e(_mac("state", body)[:18])
        if not hmac.compare_digest(expected, sig):
            return None
        raw = json.loads(_b64d(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return _coerce(raw, case_id)


def media_id(filename: str) -> str:
    """Opaque, unguessable id for a bundled image (no subject name in the URL)."""
    return _b64e(_mac("media", filename)[:15])
