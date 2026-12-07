"""Client for appserver-mcp, which does all SSH, JDWP and server changes for PulseJDWP.

PulseJDWP never opens a debugger socket, edits a startup script or restarts a server
itself. It calls appserver-mcp tools over stdio, so it inherits that server's safety
model: JDWP bound to 127.0.0.1 and reached through an SSH tunnel, snapshot breakpoints
that never suspend the JVM, preview-then-confirm plans with backups, an audit log,
protected sessions and redaction.

PULSE_SIMULATE=true (the default when no appserver-mcp command is configured) swaps in
SimulatedAppServer, which answers in the same text format for demos and tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Protocol

_TRUE = {"1", "true", "yes", "on"}


class AppServer(Protocol):
    simulated: bool

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float = 120.0) -> str: ...

    async def close(self) -> None: ...


def _text(result: Any) -> str:
    parts = [getattr(block, "text", "") for block in (getattr(result, "content", None) or [])]
    text = "\n".join(p for p in parts if p)
    if getattr(result, "isError", False) and not text.startswith("❌"):
        text = "❌ " + (text or "tool error")
    return text


def _default_command() -> tuple[str, list[str], str]:
    """appserver-mcp next to this repo: its venv python with -m appserver_mcp (App Control blocks .exe stubs)."""
    root = Path(__file__).resolve().parents[3] / "appserver-mcp"
    exe = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if exe.is_file():
        return str(exe), ["-m", "appserver_mcp"], str(root)
    return "uvx", ["appserver-mcp"], ""


class StdioAppServer:
    """Long-lived stdio session. One background task owns the MCP context; callers share the session."""

    simulated = False

    def __init__(self) -> None:
        self._session: Any = None
        self._task: asyncio.Task | None = None
        self._ready: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self._error: BaseException | None = None
        self._lock = asyncio.Lock()

    def _params(self) -> Any:
        from mcp import StdioServerParameters

        command = os.environ.get("APPSERVER_MCP_COMMAND", "").strip()
        raw_args = os.environ.get("APPSERVER_MCP_ARGS", "").strip()
        cwd = os.environ.get("APPSERVER_MCP_CWD", "").strip()
        if not command:
            command, args, default_cwd = _default_command()
            cwd = cwd or default_cwd
        elif raw_args.startswith("["):
            args = json.loads(raw_args)
        else:
            args = shlex.split(raw_args) if raw_args else []
        env = os.environ.copy()
        # PulseJDWP exists to debug, so jdwp_* tools are on unless the operator turns them off.
        env.setdefault("APPSERVER_ENABLE_DEBUG", "true")
        return StdioServerParameters(command=command, args=args, env=env, cwd=cwd or None)

    async def _run(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        assert self._ready is not None and self._stop is not None
        try:
            async with stdio_client(self._params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self._session = session
                    self._ready.set()
                    await self._stop.wait()
        except BaseException as exc:  # noqa: BLE001 - reported to the caller that is waiting
            self._error = exc
        finally:
            self._session = None
            self._ready.set()

    async def _ensure(self) -> Any:
        async with self._lock:
            if self._session is not None:
                return self._session
            self._error = None
            self._ready = asyncio.Event()
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name="appserver-mcp")
            await asyncio.wait_for(self._ready.wait(), timeout=60)
            if self._session is None:
                raise RuntimeError(f"appserver-mcp did not start: {self._error!r}")
            return self._session

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float = 120.0) -> str:
        session = await self._ensure()
        result = await asyncio.wait_for(session.call_tool(tool, arguments), timeout=timeout)
        return _text(result)

    async def close(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, Exception):
                self._task.cancel()
        self._task = None


def simulate_enabled() -> bool:
    raw = os.environ.get("PULSE_SIMULATE")
    if raw is None:
        raw = os.environ.get("JDWP_SIMULATE")
    if raw is None:
        return not os.environ.get("APPSERVER_MCP_COMMAND")
    return raw.strip().lower() in _TRUE


_CLIENT: AppServer | None = None


def get_appserver() -> AppServer:
    global _CLIENT
    if _CLIENT is None:
        if simulate_enabled():
            from backend.appserver.simulated import SimulatedAppServer

            _CLIENT = SimulatedAppServer()
        else:
            _CLIENT = StdioAppServer()
    return _CLIENT


def set_appserver(client: AppServer | None) -> None:
    """Swap the client (tests)."""
    global _CLIENT
    _CLIENT = client


# ---------------------------------------------------------------------------
# Output parsing. appserver-mcp answers in text; these read the stable parts.
# ---------------------------------------------------------------------------

_PLAN_ID = re.compile(r"plan_id='([^']+)'")
_DEBUG_SESSION = re.compile(r"debug_session:\s*`([^`]+)`")
_JDWP_PORT = re.compile(r"\(port (\d+),")


def failed(text: str) -> bool:
    return text.lstrip().startswith("❌")


def plan_id_from(text: str) -> str:
    m = _PLAN_ID.search(text or "")
    return m.group(1) if m else ""


def preview_body(text: str) -> str:
    """Preview text without the plan_id footer, for comparing two previews."""
    return re.split(r"\n\s*plan_id:", text or "", maxsplit=1)[0].strip()


def debug_session_from(text: str) -> str:
    m = _DEBUG_SESSION.search(text or "")
    return m.group(1) if m else ""


def jdwp_state(text: str) -> tuple[bool, int | None]:
    """(enabled, port) from jdwp_status output."""
    first = (text or "").splitlines()[0] if text else ""
    enabled = first.rstrip().endswith("ENABLED")
    m = _JDWP_PORT.search(text or "")
    return enabled, (int(m.group(1)) if m else None)


def parse_snapshots(text: str) -> list[dict[str, Any]]:
    """Read jdwp_wait_for_hits output (one block per hit) into thread, location, locals, fields and frames."""
    snaps: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    section = ""
    for line in (text or "").splitlines():
        if line.startswith("🎯"):
            cur = {"header": line.strip(), "thread": "", "location": "", "exception": "", "locals": [], "fields": [], "frames": []}
            snaps.append(cur)
            section = ""
            continue
        if cur is None:
            continue
        stripped = line.strip()
        if stripped.startswith("• "):
            body = stripped[2:]
            section = ""
            if body.startswith("Thread:"):
                cur["thread"] = body.split(":", 1)[1].strip()
            elif body.startswith("Location:"):
                cur["location"] = body.split(":", 1)[1].strip()
            elif body.startswith("Exception:"):
                cur["exception"] = body.split(":", 1)[1].strip()
            elif body.startswith("Locals (frame 0)"):
                section = "locals"
            elif body.startswith("this fields"):
                section = "fields"
            elif body.startswith("Stack"):
                section = "frames"
            elif body.startswith("Source"):
                section = "source"
            continue
        if section in ("locals", "fields") and " = " in stripped:
            name, raw = stripped.split(" = ", 1)
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = raw
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            cur[section].append({"name": name.strip(), "value": value})
        elif section == "frames" and stripped.startswith("at "):
            cur["frames"].append(stripped[3:])
    return snaps


def log(msg: str) -> None:
    print(f"[pulse] {msg}", file=sys.stderr)
