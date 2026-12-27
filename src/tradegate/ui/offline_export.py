"""Build a portable single-file, offline copy of the read-only Order Preflight.

The file inlines the same maintained assets the hosted page serves (``preflight.js`` engine,
``preflight-ui.js`` controller, ``styles.css`` and the ``#preflightView`` markup), so there is no
second calculation implementation. Elements marked ``data-hosted-only`` (server and on-device AI)
are removed, or hidden when the controller still references them, and a Content-Security-Policy
with ``connect-src 'none'`` blocks every network request from the page.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
from html.parser import HTMLParser
from importlib import resources

from tradegate import __version__
from tradegate.ui.build_info import REVISION_RE, build_revision, sha256_hex

_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
INLINED_ASSETS = ("preflight.js", "preflight-ui.js", "styles.css")
_THEME_JS = (
    "document.documentElement.dataset.theme = window.matchMedia && "
    'window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";'
)
_OFFLINE_CSS = """
.tg-offline-bar { display: flex; flex-wrap: wrap; gap: 6px 14px; align-items: baseline; padding: 12px 16px;
  margin: 12px 12px 0; border: 2px solid #f5a524; border-radius: 12px; background: rgba(245, 165, 36, 0.12);
  font-size: 13px; line-height: 1.45; }
.tg-offline-bar strong { font-size: 14px; letter-spacing: 0.02em; }
.tg-offline-stamp { font-size: 11px; opacity: 0.8; overflow-wrap: anywhere; }
"""
_ICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' "
    "height='32' rx='8' fill='%23111318'/%3E%3Cpath d='M12 16.5l2.8 2.8L20.5 13' fill='none' stroke='%2330d158' "
    "stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E"
)


class _Spans(HTMLParser):
    """Record source offsets of #preflightView and every data-hosted-only element."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self._source = source
        self._line_starts = [0]
        for line in source.splitlines(keepends=True):
            self._line_starts.append(self._line_starts[-1] + len(line))
        self._stack: list[tuple[str, int, int, dict[str, str | None]]] = []
        self.section: tuple[int, int] | None = None
        # (element start, start-tag end, element end, has id)
        self.hosted_only: list[tuple[int, int, int, bool]] = []

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_starts[line - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        start = self._offset()
        tag_end = start + len(self.get_starttag_text() or "")
        attr_map = dict(attrs)
        if tag in _VOID:
            if "data-hosted-only" in attr_map:
                self.hosted_only.append((start, tag_end, tag_end, "id" in attr_map))
            return
        self._stack.append((tag, start, tag_end, attr_map))

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID or not any(open_tag == tag for open_tag, *_ in self._stack):
            return
        while True:
            open_tag, start, tag_end, attrs = self._stack.pop()
            if open_tag == tag:
                break
        end = self._source.index(">", self._offset()) + 1
        if attrs.get("id") == "preflightView":
            self.section = (start, end)
        if "data-hosted-only" in attrs:
            self.hosted_only.append((start, tag_end, end, "id" in attrs))


def _preflight_markup(index_html: str) -> str:
    spans = _Spans(index_html)
    spans.feed(index_html)
    spans.close()
    if spans.section is None:
        raise RuntimeError("index.html has no #preflightView section")
    sec_start, sec_end = spans.section
    section = index_html[sec_start:sec_end]
    edits: list[tuple[int, int, str]] = []
    for start, tag_end, end, has_id in spans.hosted_only:
        if not sec_start <= start < sec_end:
            continue
        if has_id:
            # Controls the controller still references stay in the DOM, hidden and inert offline.
            attrs = index_html[start:tag_end].rstrip(">").split()
            if "hidden" not in attrs:
                edits.append((tag_end - 1 - sec_start, tag_end - 1 - sec_start, " hidden"))
        else:
            edits.append((start - sec_start, end - sec_start, ""))
    # Drop edits inside a removed element, then apply from the end so earlier offsets stay valid.
    removals = [(s, e) for s, e, r in edits if not r]
    edits = [ed for ed in edits if not any(s <= ed[0] and ed[1] <= e and (s, e) != ed[:2] for s, e in removals)]
    for start, end, replacement in sorted(edits, reverse=True):
        section = section[:start] + replacement + section[end:]
    tabpanel = ' role="tabpanel" aria-labelledby="modePreflightBtn"'
    if section.count(tabpanel) != 1:
        raise RuntimeError("unexpected #preflightView attributes")
    return section.replace(tabpanel, ' aria-label="Read-only order preflight"', 1)


def _lf(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _script_hash(code: str) -> str:
    digest = hashlib.sha256(code.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def build_offline_html(revision: str | None = None) -> str:
    """Return the single-file offline Order Preflight HTML.

    ``revision`` is recorded in the stamp only when it is a full git commit SHA; otherwise the
    revision established by :func:`build_revision` (build argument or public Git install) is used.
    """
    if revision is not None and not REVISION_RE.fullmatch(revision):
        raise ValueError("revision must be a full 40-character lowercase git commit SHA")
    revision = revision or build_revision()
    static = resources.files("tradegate.ui").joinpath("static")
    raw = {name: static.joinpath(name).read_bytes() for name in INLINED_ASSETS}
    # Browsers normalise CRLF to LF before hashing inline scripts, so serialise with LF throughout.
    text = {name: _lf(payload.decode("utf-8")) for name, payload in raw.items()}
    for name in ("preflight.js", "preflight-ui.js"):
        if "</script" in text[name].lower():
            raise RuntimeError(f"{name} cannot be inlined: it contains a closing script tag")
    if "</style" in text["styles.css"].lower():
        raise RuntimeError("styles.css cannot be inlined: it contains a closing style tag")

    section = _preflight_markup(_lf(static.joinpath("index.html").read_bytes().decode("utf-8")))
    # Hash the LF-normalised text that is embedded, so the stamp is identical on any checkout.
    hashes = {name: sha256_hex(value.encode("utf-8")) for name, value in text.items()}
    stamp = {
        "product": "TradeGate Order Preflight (offline file)",
        "version": __version__,
        "revision": revision,
        "assets_sha256_lf": hashes,
    }
    scripts = [_THEME_JS, text["preflight.js"], text["preflight-ui.js"]]
    csp = (
        "default-src 'none'; script-src " + " ".join(_script_hash(s) for s in scripts) + "; "
        "style-src 'unsafe-inline'; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'"
    )
    source_label = f"source {revision[:12]}" if revision else "source revision not recorded"
    script_tags = "\n".join(f"<script>{s}</script>" for s in scripts)
    return f"""<!DOCTYPE html>
<html lang="en" data-tg-offline="1" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<meta name="referrer" content="no-referrer">
<meta name="tradegate-build" content="{html.escape(json.dumps(stamp, sort_keys=True), quote=True)}">
<title>TradeGate Order Preflight · Offline file</title>
<link rel="icon" type="image/svg+xml" href="{_ICON}">
<style>{text["styles.css"]}</style>
<style>{_OFFLINE_CSS}</style>
</head>
<body>
<div class="shell">
<header class="tg-offline-bar" id="tgOfflineBar">
<strong>OFFLINE FILE · Read-only Order Preflight</strong>
<span>Runs only in this browser tab: no network, accounts, broker or AI, and this page saves nothing.
Use Clear All to erase your inputs. Informational only &mdash; nothing is sent, placed or enforced.</span>
<span class="tg-offline-stamp mono" id="tgOfflineStamp">TradeGate {html.escape(__version__)} ·
{html.escape(source_label)} · engine sha256 {hashes["preflight.js"][:12]} ·
controller sha256 {hashes["preflight-ui.js"][:12]}</span>
</header>
<main class="mode-content">
{section}
</main>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
</div>
{script_tags}
</body>
</html>
"""
