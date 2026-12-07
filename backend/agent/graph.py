"""LangGraph debug session. Every remote action goes through appserver-mcp.

Flow:
  ingest → connect → evidence → (JDWP on?) ─ yes → prepare_capture → capture
                                          └ no  → prepare_enable → enable_gate → prepare_capture
  capture → diagnose → signoff_gate → cleanup → (Pulse enabled JDWP?) → disable_gate → report

Rules:
- Nothing is changed on a server without a human gate. A gate shows appserver-mcp's own
  preview (diff and restart command) and applies exactly that plan.
- Breakpoints are snapshot-only: the JVM captures locals and resumes at once. No thread
  is ever suspended, so there is no watchdog to forget.
- JDWP stays on 127.0.0.1 and is reached over appserver-mcp's SSH tunnel.
- Debug sessions are detached and breakpoints cleared before the session ends, and the
  JDWP flag Pulse added is offered for removal.
- If live capture is not possible (host unreachable, debug disabled, protected session,
  gate rejected, nothing hit), the diagnosis still runs on the stack and evidence and says so.

Prepare nodes do the read-only work (previews) and raise the gate; gate nodes only call
interrupt() first, so nothing before it is repeated when LangGraph re-runs them on resume.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from backend.agent.state import DebugSessionState
from backend.appserver.client import (
    debug_session_from,
    failed,
    get_appserver,
    jdwp_state,
    parse_snapshots,
    plan_id_from,
    preview_body,
)
from backend.llm.streamer import stream_diagnosis
from backend.parsers.stacktrace import analyze_stack
from backend.skills.registry import match_skills
from backend.sources import source_snippet
from backend.store import DATA, STORE

class SyncBackedSqliteSaver(SqliteSaver):
    """SqliteSaver with the async methods LangGraph's astream needs.

    The stock SqliteSaver raises on every async method, so the graph could not run.
    These delegate to the sync methods (short local SQLite calls, guarded by the
    saver's own lock). The sync API stays available for GRAPH.get_state.
    """

    async def aget_tuple(self, config):
        return self.get_tuple(config)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        for item in list(self.list(config, filter=filter, before=before, limit=limit)):
            yield item

    async def aput(self, config, checkpoint, metadata, new_versions):
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        return self.put_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id):
        return self.delete_thread(thread_id)


DATA.parent.mkdir(parents=True, exist_ok=True)
_checkpoint = sqlite3.connect(str(DATA.parent / "checkpoints.sqlite"), check_same_thread=False)
memory = SyncBackedSqliteSaver(_checkpoint)
memory.setup()

BASE_EVIDENCE = ("appserver_exception_summary", "appserver_health_signals")
GATE_ENABLE = "Startup Script & JDWP Port Injection"
GATE_CAPTURE = "Live Snapshot Breakpoints"
GATE_SIGNOFF = "Root Cause & Remediation Sign-off"
GATE_CLEANUP = "JDWP Cleanup"


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except ValueError:
        return default


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _emit(state: DebugSessionState, kind: str, **payload: Any) -> None:
    STORE.emit(state["session_id"], kind, payload)


def _addr(state: DebugSessionState) -> dict[str, str]:
    args = {"session_name": state.get("ssh_session") or "default"}
    if state.get("appserver_target"):
        args["target"] = state["appserver_target"]
    return args


async def _call(state: DebugSessionState, tool: str, args: dict[str, Any], timeout: float = 120.0) -> str:
    """Call an appserver-mcp tool and show the call and its output on the console."""
    shown = {k: v for k, v in args.items() if k != "stack_trace"}
    command = f"{tool}({json.dumps(shown, ensure_ascii=False)})"
    try:
        out = await get_appserver().call(tool, args, timeout=timeout)
    except Exception as exc:  # appserver-mcp not installed, crashed, or timed out
        out = f"❌ appserver-mcp call failed: {type(exc).__name__}: {exc}"
    _emit(state, "mcp_command", command=command, output=out[:4000])
    return out


def _raise_gate(state: DebugSessionState, pending: dict[str, Any]) -> None:
    """Show a gate in the console and the queue. Runs once, in the prepare node."""
    session = STORE.sessions[state["session_id"]]
    session["pending_human_approval"] = pending
    session["status"] = "attention"
    STORE.save_session(state["session_id"])
    # The gate name travels as `gate`: `kind` is the event type on the console stream.
    _emit(state, "human_gate", status="attention", gate=pending.get("kind"), summary=pending.get("summary"), diff=pending.get("diff", ""))


def _approved(decision: Any) -> bool:
    return bool(isinstance(decision, dict) and decision.get("approved"))


async def _apply_plan(state: DebugSessionState, tool: str, pending: dict[str, Any]) -> tuple[bool, str]:
    """Apply the approved plan. If it expired, apply a fresh one only if its preview is identical."""
    out = await _call(state, tool, {**_addr(state), "plan_id": pending["planId"], "confirm": True}, timeout=600)
    if not failed(out):
        return True, out
    if "expired" not in out and "Unknown plan_id" not in out:
        return False, out
    fresh = await _call(state, tool, {**_addr(state), "restart_now": True})
    if failed(fresh) or preview_body(fresh) != preview_body(pending.get("preview", "")):
        return False, (
            f"The approved {tool} plan expired and a new preview differs from what was approved, "
            "so nothing was applied. Start a new Debug Session to review it."
        )
    out = await _call(state, tool, {**_addr(state), "plan_id": plan_id_from(fresh), "confirm": True}, timeout=600)
    return (not failed(out)), out


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

async def ingest_stack_and_skills(state: DebugSessionState) -> dict[str, Any]:
    target = STORE.targets.get(state.get("target_id") or "", {})
    prefix = state.get("package_prefix") or target.get("packagePrefix") or ""
    analysis = analyze_stack(state.get("issue_stack_trace") or "", [prefix] if prefix else [])
    skills = match_skills(state.get("issue_stack_trace") or "", state.get("active_skill_ids") or [])
    evidence_tools = list(dict.fromkeys([*BASE_EVIDENCE, *(t for s in skills for t in s.get("evidenceTools") or [])]))
    owned = [f for f in analysis["frames"] if f["applicationFrame"] and f["line"] > 0]
    snippet = source_snippet(target.get("sourceRoot") or "", owned[0]["file"], owned[0]["line"]) if owned else ""
    root = analysis["root"] or {}
    detail = f"{len(analysis['frames'])} frames, root cause {root.get('exception', '?')}, {len(skills)} skill(s)"
    _emit(state, "lifecycle_step", status="info", stepper="Stack Ingested", detail=detail)
    if snippet:
        _emit(state, "jdwp_event", event="source", command=f"{owned[0]['file']}:{owned[0]['line']}", output=snippet)
    return {
        "parsed_frames": analysis["frames"],
        "exception_chain": analysis["chain"],
        "root_cause_exception": analysis["root"],
        "breakpoint_candidates": analysis["candidates"],
        "active_skill_ids": [skill["id"] for skill in skills],
        "skill_instructions": "\n\n".join(skill["systemInstructions"] for skill in skills),
        "skill_evidence_tools": evidence_tools,
        "package_prefix": prefix,
        "source_snippet": snippet,
        "status": "info",
        "stepper": "Stack Ingested",
    }


async def connect_and_discover(state: DebugSessionState) -> dict[str, Any]:
    _emit(state, "lifecycle_step", status="info", stepper="Evidence Gathered", detail="Connecting through appserver-mcp")
    session_name = state.get("ssh_session") or "default"
    sessions = await _call(state, "appserver_list_sessions", {})
    if failed(sessions):
        return {"mcp_ok": False, "live_note": "appserver-mcp is not available, so no host evidence or live capture."}
    if f"🟢 {session_name}:" not in sessions:
        out = await _call(state, "appserver_connect", {"session_name": session_name}, timeout=60)
        if failed(out):
            return {"mcp_ok": False, "live_note": f"Could not connect SSH session '{session_name}': {out[:300]}"}
    described = await _call(state, "appserver_describe", _addr(state))
    if failed(described):
        return {"mcp_ok": False, "live_note": f"Target not found on the host: {described[:300]}"}
    family = ""
    first = described.splitlines()[0] if described else ""
    if "(" in first:
        family = first.split("(", 1)[1].split(",", 1)[0].strip()
    return {"mcp_ok": True, "runtime_family": family, "evidence": [{"tool": "appserver_describe", "output": described}]}


async def gather_evidence(state: DebugSessionState) -> dict[str, Any]:
    evidence = list(state.get("evidence") or [])
    for tool in state.get("skill_evidence_tools") or BASE_EVIDENCE:
        out = await _call(state, tool, _addr(state), timeout=180)
        if not failed(out):
            evidence.append({"tool": tool, "output": out})
    status = await _call(state, "jdwp_status", _addr(state))
    update: dict[str, Any] = {"evidence": evidence, "stepper": "Evidence Gathered"}
    if failed(status):
        update["live_note"] = f"Live capture is off for this target: {status[:300]}"
    else:
        enabled, port = jdwp_state(status)
        update.update(jdwp_enabled=enabled, discovered_jdwp_port=port)
        locations, catch = _capture_targets(state)
        if not locations and not catch:
            # Do not offer a JDWP restart when there is nothing to put a breakpoint on.
            update["live_note"] = NO_CAPTURE_TARGET
    _emit(state, "lifecycle_step", status="info", stepper="Evidence Gathered", detail=f"{len(evidence)} evidence item(s)")
    return update


async def prepare_enable(state: DebugSessionState) -> dict[str, Any]:
    preview = await _call(state, "jdwp_enable", {**_addr(state), "restart_now": True})
    pid = plan_id_from(preview)
    if failed(preview) or not pid:
        return {"live_note": f"JDWP could not be planned: {preview[:300]}"}
    pending = {
        "id": uuid.uuid4().hex[:8],
        "kind": GATE_ENABLE,
        "tool": "jdwp_enable",
        "planId": pid,
        "preview": preview,
        "summary": (
            f"Enable loopback-only JDWP on {state.get('appserver_target') or 'the target'} and restart it. "
            "appserver-mcp backs up the file first; the debug port is reachable only through the SSH tunnel."
        ),
        "diff": preview_body(preview),
    }
    _raise_gate(state, pending)
    return {"pending_human_approval": pending, "status": "attention", "stepper": "JDWP Enabled"}


async def enable_gate(state: DebugSessionState) -> dict[str, Any]:
    pending = state.get("pending_human_approval") or {}
    decision = interrupt(pending)
    if not _approved(decision):
        _emit(state, "lifecycle_step", status="info", stepper="JDWP Enabled", detail="rejected; diagnosing without live data")
        return {"pending_human_approval": None, "approval": decision, "status": "info",
                "live_note": "The operator rejected enabling JDWP, so no live snapshot was taken."}
    ok, out = await _apply_plan(state, "jdwp_enable", pending)
    update: dict[str, Any] = {"pending_human_approval": None, "approval": decision, "status": "info"}
    if not ok:
        update["live_note"] = f"Enabling JDWP failed: {out[:300]}"
        if "✅ Loopback JDWP enabled" in out:  # config changed even though the restart failed
            update["jdwp_enabled_by_pulse"] = True
        _emit(state, "lifecycle_step", status="danger", stepper="JDWP Enabled", detail="apply failed")
        return update
    update["jdwp_enabled_by_pulse"] = True
    await _call(state, "appserver_wait_healthy", {**_addr(state), "timeout_seconds": 180}, timeout=240)
    status = await _call(state, "jdwp_status", _addr(state))
    enabled, port = jdwp_state(status)
    update.update(jdwp_enabled=enabled, discovered_jdwp_port=port)
    if not enabled:
        update["live_note"] = "JDWP was configured but the restarted JVM is not listening yet."
    _emit(state, "lifecycle_step", status="info", stepper="JDWP Enabled", detail=f"port {port}" if enabled else "not listening")
    return update


NO_CAPTURE_TARGET = "No application frame with a line number was found, so there is nowhere to set a breakpoint."


def _capture_targets(state: DebugSessionState) -> tuple[list[dict[str, Any]], str]:
    """Line breakpoints to arm, and the exception class to catch (only when app packages are known)."""
    locations = (state.get("breakpoint_candidates") or [])[: _int_env("PULSE_MAX_BREAKPOINTS", 2, 1, 5)]
    root = (state.get("root_cause_exception") or {}).get("exception", "")
    # The catch is filtered to the app packages, so it can only fire when app code is on the stack.
    app_on_stack = any(f.get("applicationFrame") for f in state.get("parsed_frames") or [])
    catch = root if "." in root and state.get("package_prefix") and app_on_stack else ""
    return locations, catch


async def prepare_capture(state: DebugSessionState) -> dict[str, Any]:
    locations, catch = _capture_targets(state)
    if not locations and not catch:
        return {"live_note": NO_CAPTURE_TARGET}
    hits = _int_env("PULSE_HITS_PER_BREAKPOINT", 3, 1, 10)
    plan_lines = [f"snapshot breakpoint {loc} (max {hits} hits, expires in 10 min)" for loc in locations]
    if catch:
        plan_lines.append(f"exception catch {catch} inside {state['package_prefix']} (snapshot)")
    pending = {
        "id": uuid.uuid4().hex[:8],
        "kind": GATE_CAPTURE,
        "summary": (
            f"Attach over the SSH tunnel and arm {len(plan_lines)} snapshot capture(s). "
            "Threads are not suspended: each hit records locals and the request continues."
        ),
        "diff": "\n".join(plan_lines),
        "locations": locations,
        "catch": catch,
    }
    if _flag("PULSE_AUTO_APPROVE_SNAPSHOTS"):
        return {"pending_human_approval": {**pending, "auto": True}}
    _raise_gate(state, pending)
    return {"pending_human_approval": pending, "status": "attention", "stepper": "Snapshot Capture"}


async def capture(state: DebugSessionState) -> dict[str, Any]:
    pending = state.get("pending_human_approval") or {}
    if not pending.get("auto"):
        decision = interrupt(pending)
        if not _approved(decision):
            return {"pending_human_approval": None, "status": "info",
                    "live_note": "The operator rejected the snapshot breakpoints, so no live data was captured."}
    update: dict[str, Any] = {"pending_human_approval": None, "status": "info", "stepper": "Snapshot Capture"}
    attached = await _call(state, "jdwp_attach", _addr(state), timeout=90)
    dbg = debug_session_from(attached)
    if failed(attached) or not dbg:
        update["live_note"] = f"Attach failed: {attached[:300]}"
        _emit(state, "lifecycle_step", status="danger", stepper="Snapshot Capture", detail="attach failed")
        return update
    update.update(debug_session=dbg, jdwp_connected=True)
    plan = await _call(state, "jdwp_plan_from_stacktrace", {"stack_trace": state.get("issue_stack_trace") or "", "debug_session": dbg})
    update["debug_plan"] = plan
    captured = await capture_snapshots(state, dbg, pending.get("locations") or [], pending.get("catch") or "")
    update.update(captured)
    return update


async def capture_snapshots(state: DebugSessionState, dbg: str, locations: list[str], catch: str) -> dict[str, Any]:
    """Arm snapshot breakpoints, wait for hits, clear them. Also used by the console's Capture more."""
    hits = _int_env("PULSE_HITS_PER_BREAKPOINT", 3, 1, 10)
    armed: list[dict[str, Any]] = []
    for loc in locations:
        out = await _call(state, "jdwp_set_breakpoint", {
            "debug_session": dbg, "location": loc, "mode": "snapshot", "hits": hits, "expires_seconds": 600,
        })
        cls, line = loc.rsplit(":", 1)
        armed.append({"className": cls, "line": int(line), "output": "armed" if not failed(out) else out[:200]})
    if catch:
        await _call(state, "jdwp_catch_exception", {
            "debug_session": dbg, "exception_class": catch, "package_filter": state.get("package_prefix") or "", "hits": hits,
        })
    wait_s = _int_env("PULSE_CAPTURE_SECONDS", 60, 5, 120)
    _emit(state, "lifecycle_step", status="agent", stepper="Snapshot Capture",
          detail=f"Waiting up to {wait_s}s for the failing request. Reproduce it now.")
    text = await _call(state, "jdwp_wait_for_hits", {"debug_session": dbg, "timeout_seconds": wait_s, "max_hits": 5}, timeout=wait_s + 30)
    await _call(state, "jdwp_clear_breakpoint", {"debug_session": dbg})
    snaps = parse_snapshots(text)
    update: dict[str, Any] = {"breakpoints": armed}
    if snaps:
        update["captured_variables"] = [
            {"threadId": s["thread"], "frame": 0, "location": s["location"], "locals": s["locals"], "fields": s["fields"], "exception": s["exception"]}
            for s in snaps
        ]
        update["thread_dumps"] = snaps[0]["frames"]
        update["live_note"] = ""
        _emit(state, "lifecycle_step", status="agent", stepper="Snapshot Capture", detail=f"{len(snaps)} snapshot(s) captured")
    else:
        update["live_note"] = f"No breakpoint was hit within {wait_s}s. Reproduce the request and use Capture more."
        _emit(state, "lifecycle_step", status="info", stepper="Snapshot Capture", detail="no hits")
    return update


async def reason_and_diagnose(state: DebugSessionState) -> dict[str, Any]:
    _emit(state, "lifecycle_step", status="agent", stepper="Root Cause Synthesized", detail="streaming diagnosis")
    parts: list[str] = []
    try:
        async for token in stream_diagnosis(state):
            parts.append(token)
            _emit(state, "llm_token", token=token, status="agent")
    except Exception as exc:  # LLM outage must not lose the session
        parts.append(f"\n[LLM call failed: {type(exc).__name__}: {exc}]")
    STORE.save_session(state["session_id"])
    return {"root_cause_summary": "".join(parts).strip(), "status": "agent", "stepper": "Root Cause Synthesized"}


async def prepare_signoff(state: DebugSessionState) -> dict[str, Any]:
    pending = {
        "id": uuid.uuid4().hex[:8],
        "kind": GATE_SIGNOFF,
        "summary": (state.get("root_cause_summary") or "Diagnosis is ready for sign-off.")[:400],
    }
    _raise_gate(state, pending)
    return {"pending_human_approval": pending, "status": "attention"}


async def signoff_gate(state: DebugSessionState) -> dict[str, Any]:
    decision = interrupt(state.get("pending_human_approval") or {})
    approved = _approved(decision)
    _emit(state, "lifecycle_step", status="info", stepper="Root Cause Synthesized", detail="signed off" if approved else "sign-off declined")
    return {"pending_human_approval": None, "signed_off": approved, "status": "info"}


async def cleanup(state: DebugSessionState) -> dict[str, Any]:
    update: dict[str, Any] = {"stepper": "Cleaned Up"}
    # The console may have detached already; the store has the current value.
    dbg = STORE.sessions.get(state["session_id"], {}).get("debug_session", state.get("debug_session")) or ""
    if dbg:
        await _call(state, "jdwp_clear_breakpoint", {"debug_session": dbg})
        await _call(state, "jdwp_detach", {"debug_session": dbg})
        update.update(debug_session="", jdwp_connected=False)
    if state.get("jdwp_enabled_by_pulse") and state.get("mcp_ok"):
        preview = await _call(state, "jdwp_disable", {**_addr(state), "restart_now": True})
        pid = plan_id_from(preview)
        if not failed(preview) and pid:
            pending = {
                "id": uuid.uuid4().hex[:8],
                "kind": GATE_CLEANUP,
                "tool": "jdwp_disable",
                "planId": pid,
                "preview": preview,
                "summary": "Remove the JDWP flag Pulse added and restart the server, so it no longer listens for a debugger.",
                "diff": preview_body(preview),
            }
            _raise_gate(state, pending)
            update.update(pending_human_approval=pending, status="attention")
        else:
            update["live_note"] = f"JDWP is still enabled; jdwp_disable could not be planned: {preview[:300]}"
    _emit(state, "lifecycle_step", status="info", stepper="Cleaned Up", detail="debug session detached" if dbg else "nothing attached")
    return update


async def disable_gate(state: DebugSessionState) -> dict[str, Any]:
    pending = state.get("pending_human_approval") or {}
    decision = interrupt(pending)
    update: dict[str, Any] = {"pending_human_approval": None, "status": "info"}
    if not _approved(decision):
        update["live_note"] = "JDWP was left enabled (loopback only) by the operator. Run jdwp_disable when done."
        return update
    ok, out = await _apply_plan(state, "jdwp_disable", pending)
    if ok:
        update["jdwp_enabled_by_pulse"] = False
        await _call(state, "appserver_wait_healthy", {**_addr(state), "timeout_seconds": 180}, timeout=240)
    else:
        update["live_note"] = f"Disabling JDWP failed: {out[:300]}"
    return update


_FIX_LINE = re.compile(r"^\W*(?:fix|suggested fix|next change|remediation)\s*:\s*(.+)$", re.I | re.M)


async def write_report(state: DebugSessionState) -> dict[str, Any]:
    report = ""
    if state.get("mcp_ok"):
        findings = state.get("live_note") or ""
        fix = _FIX_LINE.search(state.get("root_cause_summary") or "")
        out = await _call(state, "appserver_incident_report", {
            **_addr(state),
            "stack_trace": state.get("issue_stack_trace") or "",
            "root_cause": (state.get("root_cause_summary") or "")[:8000],
            "fix": fix.group(1).strip() if fix else "",
            "findings": findings,
            "save": True,
        })
        report = "" if failed(out) else out
    final = "success" if state.get("signed_off") else "attention"
    _emit(state, "lifecycle_step", status=final, stepper="Cleaned Up", detail="report written" if report else "done", final=True)
    return {"incident_report": report, "status": final, "stepper": "Cleaned Up", "pending_human_approval": None}


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _after_connect(state: DebugSessionState) -> str:
    return "gather_evidence" if state.get("mcp_ok") else "reason_and_diagnose"


def _after_evidence(state: DebugSessionState) -> str:
    if state.get("live_note"):
        return "reason_and_diagnose"
    return "prepare_capture" if state.get("jdwp_enabled") else "prepare_enable"


def _live_or_diagnose(next_node: str):
    def route(state: DebugSessionState) -> str:
        return "reason_and_diagnose" if state.get("live_note") else next_node

    return route


def _after_cleanup(state: DebugSessionState) -> str:
    pending = state.get("pending_human_approval") or {}
    return "disable_gate" if pending.get("kind") == GATE_CLEANUP else "write_report"


def build_graph():
    g = StateGraph(DebugSessionState)
    for name, fn in [
        ("ingest_stack_and_skills", ingest_stack_and_skills),
        ("connect_and_discover", connect_and_discover),
        ("gather_evidence", gather_evidence),
        ("prepare_enable", prepare_enable),
        ("enable_gate", enable_gate),
        ("prepare_capture", prepare_capture),
        ("capture", capture),
        ("reason_and_diagnose", reason_and_diagnose),
        ("prepare_signoff", prepare_signoff),
        ("signoff_gate", signoff_gate),
        ("cleanup", cleanup),
        ("disable_gate", disable_gate),
        ("write_report", write_report),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "ingest_stack_and_skills")
    g.add_edge("ingest_stack_and_skills", "connect_and_discover")
    g.add_conditional_edges("connect_and_discover", _after_connect, ["gather_evidence", "reason_and_diagnose"])
    g.add_conditional_edges("gather_evidence", _after_evidence, ["reason_and_diagnose", "prepare_capture", "prepare_enable"])
    g.add_conditional_edges("prepare_enable", _live_or_diagnose("enable_gate"), ["enable_gate", "reason_and_diagnose"])
    g.add_conditional_edges("enable_gate", _live_or_diagnose("prepare_capture"), ["prepare_capture", "reason_and_diagnose"])
    g.add_conditional_edges("prepare_capture", _live_or_diagnose("capture"), ["capture", "reason_and_diagnose"])
    g.add_edge("capture", "reason_and_diagnose")
    g.add_edge("reason_and_diagnose", "prepare_signoff")
    g.add_edge("prepare_signoff", "signoff_gate")
    g.add_edge("signoff_gate", "cleanup")
    g.add_conditional_edges("cleanup", _after_cleanup, ["disable_gate", "write_report"])
    g.add_edge("disable_gate", "write_report")
    g.add_edge("write_report", END)
    return g.compile(checkpointer=memory)


GRAPH = build_graph()
