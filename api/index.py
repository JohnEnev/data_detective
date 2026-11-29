"""Vercel Python Serverless entrypoint for Data Detective."""

from __future__ import annotations

import shutil
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RUNTIME_DIR = Path("/tmp/data_detective_runtime")
RUNTIME_DB = RUNTIME_DIR / "cache.db"
RUNTIME_ASSETS = RUNTIME_DIR / "assets"


def _prepare_runtime() -> tuple[Path, Path]:
    """Copy bundled prewarmed cache.db and assets/ into writable /tmp on cold start."""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    bundled_db = ROOT / "cache.db"
    if bundled_db.exists() and not RUNTIME_DB.exists():
        shutil.copy2(bundled_db, RUNTIME_DB)
    bundled_assets = ROOT / "assets"
    if bundled_assets.exists() and not RUNTIME_ASSETS.exists():
        shutil.copytree(bundled_assets, RUNTIME_ASSETS, dirs_exist_ok=True)
    else:
        RUNTIME_ASSETS.mkdir(parents=True, exist_ok=True)
    return RUNTIME_DB, RUNTIME_ASSETS


from server import AppState, make_handler  # noqa: E402

_db_path, _assets_dir = _prepare_runtime()
_state = AppState(db_path=_db_path, assets_dir=_assets_dir)
_BaseHandler = make_handler(_state)


class handler(_BaseHandler, BaseHTTPRequestHandler):
    """Explicit BaseHTTPRequestHandler subclass for Vercel Python function discovery."""

    def do_GET(self) -> None:  # noqa: N802
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        super().do_POST()
