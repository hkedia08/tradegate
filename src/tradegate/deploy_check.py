"""Read-only check that a TradeGate deployment serves this installed package's source.

Usage::

    python -m tradegate.deploy_check --url https://example.test [--expect-revision <git SHA>] [--expect-workspace]

Only GET requests are issued. The check fails when the deployed browser assets, the MCP
setup kit's tool list, the package version or the reported revision differ from this package.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from http.client import HTTPException
from typing import Any
from urllib.request import Request, urlopen

from tradegate import __version__
from tradegate.ui.build_info import REVISION_RE, local_asset_hashes, sha256_hex
from tradegate.ui.policy import build_mcp_config_payload

Fetch = Callable[[str], bytes]


def _default_fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "tradegate-deploy-check"})  # noqa: S310
    with urlopen(request, timeout=20) as response:  # noqa: S310
        return response.read()


def check_deployment(
    base_url: str,
    expected_revision: str | None = None,
    fetch: Fetch = _default_fetch,
    *,
    expect_workspace: bool = False,
) -> dict[str, Any]:
    """Compare a deployment with this package; ``problems`` is empty only when it serves this source."""
    base = base_url.rstrip("/")
    problems: list[str] = []
    expected_assets = local_asset_hashes()

    health = json.loads(fetch(base + "/healthz"))
    if health.get("ok") is not True:
        problems.append("/healthz did not report ok")
    build = health.get("build")
    if not isinstance(build, dict):
        problems.append("/healthz has no build metadata (deployment predates this check)")
        build = {}
    elif build.get("version") != __version__:
        problems.append(f"version {build.get('version')!r} != expected {__version__!r}")
    if expected_revision is not None and build.get("revision") != expected_revision.lower():
        problems.append(f"revision {build.get('revision')!r} != expected {expected_revision.lower()!r}")

    served: dict[str, str] = {}
    for route, expected in expected_assets.items():
        served[route] = sha256_hex(fetch(base + route))
        if served[route] != expected:
            problems.append(f"{route} sha256 {served[route][:12]} != source {expected[:12]}")
        reported = (build.get("assets") or {}).get(route)
        if build and reported != served[route]:
            problems.append(f"{route} /healthz hash does not match the served bytes")

    tools = json.loads(fetch(base + "/api/mcp-config")).get("tools")
    expected_tools = build_mcp_config_payload()["tools"]
    if tools != expected_tools:
        problems.append(f"MCP setup kit tools {tools!r} != source {expected_tools!r}")

    if expect_workspace:
        try:
            account = json.loads(fetch(base + "/api/account"))
        except (HTTPException, OSError, ValueError):
            problems.append("/api/account unavailable or invalid JSON")
        else:
            if (
                not isinstance(account, dict)
                or account.get("enabled") is not True
                or account.get("authenticated") is not False
            ):
                problems.append("/api/account must report enabled=true and authenticated=false for a workspace")

    return {
        "url": base,
        "ok": not problems,
        "problems": problems,
        "expected": {"version": __version__, "revision": expected_revision, "assets": expected_assets},
        "deployed": {"version": build.get("version"), "revision": build.get("revision"), "assets": served},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that a TradeGate deployment serves this package's source.")
    parser.add_argument("--url", required=True, help="Deployment base URL, e.g. https://example.test")
    parser.add_argument("--expect-revision", help="Full 40-character git SHA the deployment must report.")
    parser.add_argument("--expect-workspace", action="store_true", help="Require enabled sign-in for Team Workspaces.")
    args = parser.parse_args(argv)
    if args.expect_revision is not None and not REVISION_RE.fullmatch(args.expect_revision.lower()):
        parser.error("--expect-revision must be a full 40-character git SHA")
    report = check_deployment(args.url, args.expect_revision, expect_workspace=args.expect_workspace)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
