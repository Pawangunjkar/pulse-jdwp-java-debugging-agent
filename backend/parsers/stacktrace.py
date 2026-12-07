"""Parse a Java stack trace: exception chain, root cause, and ranked breakpoint candidates.

The root cause is the deepest `Caused by:`. Its application frames are ranked first,
because that is where the bad value was used. Framework frames, generated proxies
(`$$`, CGLIB) and frames without a line number never become breakpoint candidates.
"""

from __future__ import annotations

import os
import re
from typing import Any

FRAME = re.compile(
    r"^\s*at\s+(?:[^\s/(]*/)*(?P<cls>[A-Za-z_$][\w$.]*)\.(?P<method>[\w$<>]+)\((?P<loc>[^)]*)\)"
)
CAUSED_BY = re.compile(r"^\s*Caused by:\s*(?P<cls>[A-Za-z_$][\w$.]*)(?::\s*(?P<msg>.*))?$")
SUPPRESSED = re.compile(r"^\s*Suppressed:\s*(?P<cls>[A-Za-z_$][\w$.]*)(?::\s*(?P<msg>.*))?$")
HEADER = re.compile(
    r"(?:^|[\s:\]>\"])(?P<cls>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+(?:Exception|Error|Throwable|Fault))(?::\s*(?P<msg>.*))?$"
)
MORE = re.compile(r"^\s*\.\.\.\s+\d+\s+(?:more|common frames omitted)\s*$")

FRAMEWORK = (
    "java.", "javax.", "jakarta.", "jdk.", "sun.", "com.sun.", "org.apache.", "org.springframework.",
    "org.hibernate.", "weblogic.", "com.ibm.", "org.jboss.", "io.undertow.", "org.eclipse.", "kotlin.",
)
GENERATED = ("$$", "$Proxy", "CGLIB", "ByteBuddy", "GeneratedMethodAccessor", "Accessor$")


def _prefixes(prefixes: list[str] | None) -> list[str]:
    raw = os.environ.get("APP_PACKAGE_PREFIXES", "")
    env = [p.strip() for p in raw.split(",") if p.strip()]
    return list(dict.fromkeys([p.strip() for p in (prefixes or []) if p and p.strip()] + env))


def _is_app(cls: str, prefixes: list[str]) -> bool:
    if prefixes:
        return any(cls.startswith(p) for p in prefixes)
    return not cls.startswith(FRAMEWORK)


def _frame(line: str) -> dict[str, Any] | None:
    m = FRAME.match(line)
    if not m:
        return None
    loc = m.group("loc").strip()
    file_name, line_no = loc, 0
    if ":" in loc:
        file_name, tail = loc.rsplit(":", 1)
        line_no = int(tail) if tail.strip().isdigit() else 0
    return {"className": m.group("cls"), "method": m.group("method"), "file": file_name.strip(), "line": line_no}


def analyze_stack(text: str, prefixes: list[str] | None = None) -> dict[str, Any]:
    """Return {chain, root, frames, candidates} for the first exception chain in `text`."""
    pkgs = _prefixes(prefixes)
    chain: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        fr = _frame(line)
        if fr is not None:
            if cur is None:
                cur = {"exception": "(unknown exception)", "message": "", "kind": "thrown", "frames": []}
                chain.append(cur)
            cur["frames"].append(fr)
            continue
        if MORE.match(line):
            continue
        m = CAUSED_BY.match(line) or SUPPRESSED.match(line)
        if m and cur is not None:
            kind = "caused_by" if line.strip().startswith("Caused by") else "suppressed"
            cur = {"exception": m.group("cls"), "message": (m.group("msg") or "").strip(), "kind": kind, "frames": []}
            chain.append(cur)
            continue
        if cur is None:
            h = HEADER.search(line)
            if h:
                cur = {"exception": h.group("cls"), "message": (h.group("msg") or "").strip(), "kind": "thrown", "frames": []}
                chain.append(cur)
        elif not cur["frames"] and len(cur["message"]) < 300:
            cur["message"] = f"{cur['message']} {line.strip()}".strip()

    main = [c for c in chain if c["kind"] != "suppressed"]
    root = main[-1] if main else None

    # Root cause first, then each outer cause, then the thrown exception, then suppressed.
    link_rank: dict[int, int] = {}
    for depth_from_root, link in enumerate(reversed(main)):
        link_rank[id(link)] = 1000 * depth_from_root
    frames: list[dict[str, Any]] = []
    index = 0
    for link in chain:
        base = link_rank.get(id(link), 8000)
        for depth, fr in enumerate(link["frames"]):
            owned = _is_app(fr["className"], pkgs)
            frames.append(
                {
                    **fr,
                    "index": index,
                    "exception": link["exception"],
                    "inRootCause": link is root,
                    "applicationFrame": owned,
                    "rank": base + depth if owned else 100_000 + index,
                }
            )
            index += 1
    frames.sort(key=lambda f: (f["rank"], f["index"]))

    candidates: list[str] = []
    for fr in frames:
        if not fr["applicationFrame"] or fr["line"] <= 0 or any(g in fr["className"] for g in GENERATED):
            continue
        loc = f"{fr['className']}:{fr['line']}"
        if loc not in candidates:
            candidates.append(loc)

    return {
        "chain": [{k: v for k, v in c.items() if k != "frames"} for c in chain],
        "root": {k: v for k, v in root.items() if k != "frames"} if root else None,
        "frames": frames,
        "candidates": candidates,
    }


def parse_stack(text: str, prefixes: list[str] | None = None) -> list[dict[str, Any]]:
    """Ranked frames for the console (root-cause application frames first)."""
    return analyze_stack(text, prefixes)["frames"]
