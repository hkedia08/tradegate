"""Build metadata reported by /healthz so a deployment can be matched to its source."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from importlib import resources
from typing import Any

from tradegate import __version__

REVISION_ENV = "TRADEGATE_BUILD_REVISION"
REVISION_RE = re.compile(r"[0-9a-f]{40}")
# Browser assets whose drift changes what visitors run; the page HTML embeds the public URL, so it is excluded.
CHECKED_ASSETS: dict[str, str] = {
    "/assets/preflight.js": "preflight.js",
    "/assets/app.js": "app.js",
    "/assets/styles.css": "styles.css",
    "/assets/workspace.js": "workspace.js",
}


def build_revision() -> str | None:
    """Return the git revision injected at image build time, or None when absent or malformed."""
    raw = os.environ.get(REVISION_ENV, "").strip().lower()
    return raw if REVISION_RE.fullmatch(raw) else None


def sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def local_asset_hashes() -> dict[str, str]:
    static = resources.files("tradegate.ui").joinpath("static")
    return {route: sha256_hex(static.joinpath(name).read_bytes()) for route, name in CHECKED_ASSETS.items()}


def build_info(static_assets: Mapping[str, tuple[str, bytes]]) -> dict[str, Any]:
    """Describe the running build from the bytes actually being served."""
    return {
        "version": __version__,
        "revision": build_revision(),
        "assets": {route: sha256_hex(static_assets[route][1]) for route in CHECKED_ASSETS if route in static_assets},
    }
