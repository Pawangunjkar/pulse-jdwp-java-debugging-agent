"""PulseJDWP API.

There is no sign-in screen (see .cursorrules). The API protects itself instead:
- With PULSE_API_TOKEN set, every /api call needs `Authorization: Bearer <token>`
  (the Vite dev proxy adds it, so the console needs no form).
- Without a token, only clients on this machine are served, and the Host header must
  be a loopback name (stops DNS rebinding).
- Every write needs the `X-Pulse-Client` header. A plain cross-site form post cannot
  send it, and adding it triggers a CORS preflight that only the console origin passes.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import os
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.errors import GraphInterrupt
from langgraph.types import Command

from backend.agent.graph import GATE_CLEANUP, GRAPH, _call, capture_snapshots
from backend.skills.registry import delete_skill, get_skill, list_skills, save_skill
from backend.store import STORE

app = FastAPI(title="PulseJDWP", version="0.2.0")
CONSOLE_ORIGINS = ["http://127.0.0.1:5173", "http://localhost:5173"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CONSOLE_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "X-Pulse-Client"],
)

_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
RUNNING: set[str] = set()
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in _LOOPBACK_NAMES


def _host_name(header: str) -> str:
    """Host header without the port: 'localhost:8099' -> 'localhost', '[::1]:8099' -> '[::1]'."""
    h = header.strip().lower()
    if h.startswith("["):
        return h.split("]", 1)[0] + "]"
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/") or path == "/api/health" or request.method == "OPTIONS":
        return await call_next(request)
    token = os.environ.get("PULSE_API_TOKEN", "").strip()
    if token:
        supplied = request.headers.get("authorization", "")
        if not supplied.startswith("Bearer ") or not hmac.compare_digest(supplied[7:].strip(), token):
            return JSONResponse({"detail": "Missing or wrong API token"}, status_code=401)
    else:
        client = request.client.host if request.client else ""
        if not _is_loopback(client) or _host_name(request.headers.get("host", "")) not in _LOOPBACK_NAMES:
            return JSONResponse(
                {"detail": "PulseJDWP only serves this machine. Set PULSE_API_TOKEN to allow remote clients."},
                status_code=403,
            )
    if request.method not in _SAFE_METHODS and not request.headers.get("x-pulse-client"):
        return JSONResponse({"detail": "Missing X-Pulse-Client header"}, status_code=403)
    return await call_next(request)


def public_session(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": state["session_id"],
        "targetId": state.get("target_id"),
        "status": state.get("status"),
        "summary": state.get("root_cause_summary") or "Waiting for the agent.",
        "stepper": state.get("stepper"),
        "stack": state.get("issue_stack_trace"),
        "frames": state.get("parsed_frames") or [],
        "exceptionChain": state.get("exception_chain") or [],
        "breakpoints": state.get("breakpoints") or [],
        "variables": state.get("captured_variables") or [],
        "threads": state.get("thread_dumps") or [],
        "evidence": state.get("evidence") or [],
        "debugPlan": state.get("debug_plan") or "",
        "liveNote": state.get("live_note") or "",
        "incidentReport": state.get("incident_report") or "",
        "sshSession": state.get("ssh_session") or "default",
        "appserverTarget": state.get("appserver_target") or "",
        "startupScript": state.get("startup_script_path"),
        "startupText": state.get("startup_script_text"),
        "jdwpPort": state.get("discovered_jdwp_port"),
        "jdwpConnected": bool(state.get("debug_session")),
        "sourceSnippet": state.get("source_snippet") or "",
        "runtimeFamily": state.get("runtime_family") or "",
        "skills": state.get("active_skill_ids") or [],
        "extraContext": state.get("extra_context"),
        "pending": _public_pending(state.get("pending_human_approval")),
        "createdAt": state.get("created_at"),
        "events": state.get("events") or [],
    }


def _public_pending(pending: dict[str, Any] | None) -> dict[str, Any] | None:
    if not pending or pending.get("auto"):
        return None
    return {"kind": pending.get("kind"), "summary": pending.get("summary"), "diff": pending.get("diff") or ""}


def _session_or_404(session_id: str) -> dict[str, Any]:
    state = STORE.sessions.get(session_id) if _ID.match(session_id or "") else None
    if not state:
        raise HTTPException(404, "Debug Session not found")
    return state


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/targets")
def targets() -> list[dict[str, Any]]:
    rows = []
    for target in STORE.targets.values():
        latest = next(
            (public_session(session) for session in reversed(list(STORE.sessions.values())) if session.get("target_id") == target["id"]),
            None,
        )
        rows.append({**target, "latestSession": latest})
    return rows


@app.post("/api/targets")
def create_target(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    target_id = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")
    if not target_id:
        raise HTTPException(400, "name is required")
    ssh_session = str(body.get("sshSession") or "default").strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:+=~-]{0,63}", ssh_session):
        raise HTTPException(400, "sshSession has invalid characters")
    STORE.targets[target_id] = {
        "id": target_id,
        "name": name,
        "domain": body.get("domain", "Core JVM"),
        "sshSession": ssh_session,
        "appserverTarget": str(body.get("appserverTarget") or "").strip(),
        "packagePrefix": body.get("packagePrefix", ""),
        "sourceRoot": body.get("sourceRoot", ""),
        "host": body.get("host", ""),
        "startupScript": body.get("startupScript", ""),
        "jdwpPort": None,
        "skills": body.get("skills") or [],
    }
    STORE.save_target(target_id)
    return STORE.targets[target_id]


@app.get("/api/skills")
def skills() -> list[dict[str, Any]]:
    return list_skills()


@app.post("/api/skills")
def create_skill(body: dict[str, Any]) -> dict[str, Any]:
    try:
        return save_skill(body)
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/skills/{skill_id}")
def update_skill(skill_id: str, body: dict[str, Any]) -> dict[str, Any]:
    body["id"] = skill_id
    return create_skill(body)


@app.delete("/api/skills/{skill_id}")
def remove_skill(skill_id: str) -> dict[str, bool]:
    if not delete_skill(skill_id):
        raise HTTPException(404, "Skill not found")
    return {"deleted": True}


@app.get("/api/sessions")
def sessions(status: str | None = None) -> list[dict[str, Any]]:
    rows = [public_session(item) for item in STORE.sessions.values()]
    if status:
        rows = [row for row in rows if row["status"] == status]
    return rows


@app.get("/api/sessions/{session_id}")
def session_detail(session_id: str) -> dict[str, Any]:
    return public_session(_session_or_404(session_id))


@app.get("/api/sessions/{session_id}/report")
def session_report(session_id: str) -> dict[str, str]:
    state = _session_or_404(session_id)
    return {"report": state.get("incident_report") or ""}


@app.post("/api/sessions")
async def start_session(body: dict[str, Any]) -> dict[str, Any]:
    target_id = body.get("targetId")
    if target_id not in STORE.targets:
        raise HTTPException(404, "Application Target not found")
    if not str(body.get("stack") or "").strip():
        raise HTTPException(400, "Paste the stack trace to debug")
    state = STORE.create_session(target_id, body.get("stack") or "", body.get("extraContext") or "", body.get("skillIds") or [])
    RUNNING.add(state["session_id"])
    asyncio.create_task(_run(state["session_id"]))
    return public_session(state)


async def _run(session_id: str, resume: dict[str, Any] | None = None) -> None:
    config = {"configurable": {"thread_id": session_id}}
    incoming: Any = Command(resume=resume) if resume else STORE.sessions[session_id]
    try:
        async for event in GRAPH.astream_events(incoming, config=config, version="v2"):
            if event.get("event") == "on_chain_end":
                output = event.get("data", {}).get("output")
                if isinstance(output, dict):
                    STORE.sessions[session_id].update({key: value for key, value in output.items() if key not in ("events", "__interrupt__")})
        STORE.save_session(session_id)
    except GraphInterrupt:
        STORE.sessions[session_id]["status"] = "attention"
        STORE.save_session(session_id)
    except Exception as exc:
        STORE.emit(session_id, "lifecycle_step", status="danger", detail=str(exc), stepper=STORE.sessions[session_id].get("stepper"), final=True)
        STORE.sessions[session_id]["status"] = "danger"
        STORE.sessions[session_id]["root_cause_summary"] = str(exc)
        STORE.save_session(session_id)
    finally:
        RUNNING.discard(session_id)


async def run_and_wait(session_id: str, resume: dict[str, Any] | None = None) -> None:
    """Run the graph to its next gate or the end (tests)."""
    RUNNING.add(session_id)
    await _run(session_id, resume)


@app.get("/api/sessions/{session_id}/stream")
async def stream(session_id: str, request: Request) -> StreamingResponse:
    _session_or_404(session_id)

    async def frames():
        # Subscribe and copy the history with no await in between: every later event
        # reaches this queue and none is in both.
        queue = STORE.subscribe(session_id)
        try:
            history = list(STORE.sessions[session_id].get("events") or [])
            for event in history:
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("final"):
                    return
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        return
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("final"):
                    return
        finally:
            STORE.unsubscribe(session_id, queue)

    return StreamingResponse(frames(), media_type="text/event-stream")


NO_STEPPING = (
    "PulseJDWP uses snapshot breakpoints: threads are never suspended, so step, continue and print are not available. "
    "Use Capture more to record the next hits."
)


@app.post("/api/sessions/{session_id}/debug")
async def debug_action(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    state = _session_or_404(session_id)
    action = str(body.get("action") or "")
    if action in {"step", "next", "cont", "print", "locals", "where"}:
        raise HTTPException(400, NO_STEPPING)
    if action not in {"capture", "threads", "detach"}:
        raise HTTPException(400, "Unsupported debug action")
    dbg = state.get("debug_session") or ""
    if not dbg:
        raise HTTPException(409, "No live JDWP session for this Debug Session")
    if session_id in RUNNING:
        raise HTTPException(409, "The agent is still working on this Debug Session")
    RUNNING.add(session_id)
    before = len(state.get("events") or [])
    try:
        if action == "threads":
            await _call(state, "jdwp_threads", {"debug_session": dbg})
        elif action == "detach":
            await _call(state, "jdwp_clear_breakpoint", {"debug_session": dbg})
            await _call(state, "jdwp_detach", {"debug_session": dbg})
            state.update(debug_session="", jdwp_connected=False)
        else:
            locations = (state.get("breakpoint_candidates") or [])[:2]
            root = (state.get("root_cause_exception") or {}).get("exception", "")
            catch = root if "." in root and state.get("package_prefix") else ""
            state.update(await capture_snapshots(state, dbg, locations, catch))
    finally:
        RUNNING.discard(session_id)
    STORE.save_session(session_id)
    events = (state.get("events") or [])[before:]
    return {"events": events, "session": public_session(state)}


@app.patch("/api/sessions/{session_id}")
def update_session(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    state = _session_or_404(session_id)
    if "extraContext" in body:
        state["extra_context"] = str(body.get("extraContext") or "")
    if "skillIds" in body:
        state["active_skill_ids"] = [str(s) for s in body.get("skillIds") or []]
    STORE.save_session(session_id)
    return public_session(state)


@app.get("/api/settings")
def read_settings() -> dict[str, str]:
    return STORE.settings


@app.put("/api/settings")
def write_settings(body: dict[str, Any]) -> dict[str, str]:
    if body.get("command"):
        STORE.settings["command"] = str(body["command"])
    if body.get("patterns"):
        STORE.settings["patterns"] = str(body["patterns"])
    STORE.save()
    return STORE.settings


@app.get("/api/queue")
def queue() -> list[dict[str, Any]]:
    rows = []
    for state in STORE.sessions.values():
        pending = _public_pending(state.get("pending_human_approval"))
        if not pending:
            continue
        frame = next((item for item in state.get("parsed_frames") or [] if item.get("applicationFrame")), {})
        rows.append(
            {
                "sessionId": state["session_id"],
                "targetId": state.get("target_id"),
                "bucket": pending.get("kind"),
                "summary": pending.get("summary"),
                "waited": state.get("created_at"),
                "diff": pending.get("diff"),
                "line": f"{frame.get('className')}:{frame.get('line')}" if frame else "",
            }
        )
    return rows


@app.post("/api/queue/{session_id}/approve")
async def approve(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    state = _session_or_404(session_id)
    approved = bool(body.get("approved", True))
    if session_id in RUNNING:
        raise HTTPException(409, "The agent is still working on this Debug Session; wait for its gate")
    snapshot = GRAPH.get_state({"configurable": {"thread_id": session_id}})
    if not snapshot.next:
        # A seeded or finished session: nothing is waiting in the graph.
        state["pending_human_approval"] = None
        state["status"] = "info" if approved else "danger"
        STORE.emit(session_id, "lifecycle_step", status=state["status"], stepper=state.get("stepper"), detail="approved" if approved else "rejected")
        return {"sessionId": session_id, "approved": approved}
    STORE.emit(session_id, "lifecycle_step", status="info", stepper=state.get("stepper"),
               detail=f"{(state.get('pending_human_approval') or {}).get('kind', 'gate')} {'approved' if approved else 'rejected'}")
    RUNNING.add(session_id)
    asyncio.create_task(_run(session_id, {"approved": approved}))
    return {"sessionId": session_id, "approved": approved}


@app.get("/api/summary")
def summary() -> dict[str, int]:
    rows = list(STORE.sessions.values())
    return {
        "active": sum(1 for item in rows if item.get("status") == "agent"),
        "queue": sum(1 for item in rows if _public_pending(item.get("pending_human_approval"))),
        "targets": len(STORE.targets),
        "skills": len(list_skills()),
        "resolved": sum(1 for item in rows if item.get("status") == "success"),
    }


def skill_or_404(skill_id: str) -> dict[str, Any]:
    skill = get_skill(skill_id)
    if not skill:
        raise HTTPException(404, "Skill not found")
    return skill


@app.on_event("shutdown")
async def _close_appserver() -> None:
    from backend.appserver.client import get_appserver

    await get_appserver().close()


__all__ = ["app", "GATE_CLEANUP", "run_and_wait"]
