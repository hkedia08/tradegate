"""Build metadata reported by /healthz so a deployment can be matched to its source."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from importlib import metadata, resources
from typing import Any

from tradegate import __version__

REVISION_ENV = "TRADEGATE_BUILD_REVISION"
REVISION_RE = re.compile(r"[0-9a-f]{40}")
# Browser assets whose drift changes what visitors run; the page HTML embeds the public URL, so it is excluded.
CHECKED_ASSETS: dict[str, str] = {
    "/assets/preflight.js": "preflight.js",
    "/assets/preflight-ui.js": "preflight-ui.js",
    "/assets/app.js": "app.js",
    "/assets/styles.css": "styles.css",
    "/assets/workspace.js": "workspace.js",
}


DISTRIBUTION = "tradegate-firewall"
# Only a pip install straight from the public source repository may report its commit.
TRUSTED_GIT_URLS = frozenset({"https://github.com/hkedia08/tradegate", "https://github.com/hkedia08/tradegate.git"})


def _installed_direct_url() -> str | None:
    try:
        return metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
    except (metadata.PackageNotFoundError, OSError, UnicodeDecodeError):
        return None


def _revision_from_direct_url(raw: str | None) -> str | None:
    """Read the commit from PEP 610 metadata of a Git install from the public repository only."""
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    url = info.get("url")
    if not isinstance(url, str) or url not in TRUSTED_GIT_URLS:
        return None
    vcs = info.get("vcs_info")
    if not isinstance(vcs, dict) or vcs.get("vcs") != "git":
        return None
    commit = vcs.get("commit_id")
    return commit if isinstance(commit, str) and REVISION_RE.fullmatch(commit) else None


def build_revision() -> str | None:
    """Return the git revision this build came from, or None when it cannot be established.

    An explicit build argument wins; an explicit but malformed value reports nothing rather than
    falling back. Without one, a pip install from the public Git repository reports its commit.
    """
    if REVISION_ENV in os.environ:
        raw = os.environ[REVISION_ENV].strip().lower()
        if raw:
            return raw if REVISION_RE.fullmatch(raw) else None
    return _revision_from_direct_url(_installed_direct_url())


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
