"""Shared session state, event bus, and seed catalog, persisted in SQLite.

Each session is one row, written when it changes. Streamed LLM tokens are not
written one by one; the session row is saved when the node finishes. An old
data/pulse-state.json is imported once.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.agent.state import new_state

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("PULSE_DATA_DIR") or (ROOT / "data"))
DB = DATA_DIR / "pulse.sqlite"
LEGACY_JSON = DATA_DIR / "pulse-state.json"
# Kept for graph.py, which puts its checkpoint database next to this one.
DATA = DB

MAX_EVENTS = 500


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: Path = DB) -> None:
        self.targets: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        # One queue per open stream: a shared queue let a dead connection take events meant for a live one.
        self.subscribers: dict[str, set[asyncio.Queue]] = {}
        self.settings: dict[str, str] = {"command": "appserver-mcp", "patterns": "setenv.sh, start.sh, Dockerfile, *.service"}
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.executescript(
            "CREATE TABLE IF NOT EXISTS targets (id TEXT PRIMARY KEY, body TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, body TEXT NOT NULL, updated TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
        loaded = self._load() or self._import_legacy(path.parent / LEGACY_JSON.name)
        self._seed_targets()
        if not loaded:
            self._seed_sessions()
        self.save()

    # -- persistence ----------------------------------------------------------
    def _load(self) -> bool:
        with self._lock:
            targets = self._db.execute("SELECT id, body FROM targets").fetchall()
            sessions = self._db.execute("SELECT id, body FROM sessions ORDER BY updated").fetchall()
            settings = self._db.execute("SELECT key, value FROM settings").fetchall()
        self.targets = {tid: json.loads(body) for tid, body in targets}
        self.sessions = {sid: json.loads(body) for sid, body in sessions}
        self.settings.update(dict(settings))
        return bool(targets or sessions)

    def _import_legacy(self, legacy: Path) -> bool:
        if not legacy.is_file():
            return False
        try:
            payload = json.loads(legacy.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        self.targets = payload.get("targets") or {}
        self.sessions = payload.get("sessions") or {}
        self.settings.update(payload.get("settings") or {})
        return True

    @staticmethod
    def _plain(state: dict[str, Any]) -> str:
        plain = {key: value for key, value in state.items() if key != "messages"}
        plain["events"] = (plain.get("events") or [])[-MAX_EVENTS:]
        return json.dumps(plain, default=str)

    def save_session(self, session_id: str) -> None:
        state = self.sessions.get(session_id)
        if state is None:
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions (id, body, updated) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET body = excluded.body, updated = excluded.updated",
                (session_id, self._plain(state), utcnow()),
            )
            self._db.commit()

    def save_target(self, target_id: str) -> None:
        target = self.targets.get(target_id)
        if target is None:
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO targets (id, body) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET body = excluded.body",
                (target_id, json.dumps(target)),
            )
            self._db.commit()

    def save(self) -> None:
        for tid in list(self.targets):
            self.save_target(tid)
        for sid in list(self.sessions):
            self.save_session(sid)
        with self._lock:
            self._db.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(self.settings.items()),
            )
            self._db.commit()

    # -- seed data ------------------------------------------------------------
    def _seed_targets(self) -> None:
        samples = [
            ("order-orchestrator", "Spring Boot", "com.ecs.oms", ["npe-root-cause-tracer"]),
            ("offer-promotion", "Kafka / Messaging", "com.ecs.mec.offer", ["kafka-consumer-deserialization"]),
            ("customer-360", "Jakarta EE", "com.ecs.crm", []),
            ("tomcat-checkout", "Tomcat", "com.example.checkout", ["npe-root-cause-tracer"]),
            ("weblogic-checkout", "WebLogic", "com.example.checkout", ["npe-root-cause-tracer"]),
            ("websphere-checkout", "WebSphere", "com.example.checkout", ["npe-root-cause-tracer"]),
        ]
        for name, domain, prefix, skills in samples:
            target = self.targets.setdefault(
                name,
                {"id": name, "name": name, "domain": domain, "packagePrefix": prefix, "skills": skills},
            )
            target.setdefault("sshSession", "default")
            target.setdefault("appserverTarget", name)
            target.setdefault("host", "")
            target.setdefault("startupScript", "")
            target.setdefault("jdwpPort", None)
            if name.endswith("checkout"):
                target.setdefault("sourceRoot", str(ROOT / "samples" / "checkout" / "src"))
            else:
                target.setdefault("sourceRoot", "")

    def _seed_sessions(self) -> None:
        success = new_state("npe-214", "order-orchestrator", "java.lang.NullPointerException\n\tat com.ecs.oms.saga.CheckoutSagaService.capture(CheckoutSagaService.java:214)\n", "taxable is unset after ATP")
        success.update(
            status="success",
            stepper="Cleaned Up",
            root_cause_summary="taxable is null at CheckoutSagaService.capture:214 because the quote line never set it.",
            parsed_frames=[{"className": "com.ecs.oms.saga.CheckoutSagaService", "method": "capture", "file": "CheckoutSagaService.java", "line": 214, "applicationFrame": True}],
            breakpoints=[{"className": "com.ecs.oms.saga.CheckoutSagaService", "line": 214, "output": "snapshot"}],
            captured_variables=[{"threadId": "http-nio-8080-exec-3", "frame": 0, "locals": [{"name": "taxable", "value": "null"}, {"name": "orderId", "value": "8c2e-demo"}]}],
            thread_dumps=["com.ecs.oms.saga.CheckoutSagaService.capture(CheckoutSagaService.java:214)"],
            active_skill_ids=["npe-root-cause-tracer"],
            signed_off=True,
            created_at=utcnow(),
            events=[{"kind": "llm_token", "at": utcnow(), "token": "taxable is null at capture:214. "}],
        )
        waiting = new_state("offer-64", "offer-promotion", "org.apache.kafka.common.errors.SerializationException\n\tat com.ecs.mec.offer.OfferListener.onMessage(OfferListener.java:64)\n", "payload bytes look like JSON")
        waiting.update(
            status="neutral",
            stepper="Stack Ingested",
            root_cause_summary="Seed session. Start a new Debug Session for this target to run the agent.",
            created_at=utcnow(),
        )
        for state in (success, waiting):
            self.sessions[state["session_id"]] = state

    # -- events and sessions --------------------------------------------------
    def emit(self, session_id: str, kind: str, payload: dict[str, Any] | None = None, **extra: Any) -> None:
        event = {"kind": kind, "at": utcnow(), **(payload or {}), **extra}
        session = self.sessions.get(session_id)
        if session is not None:
            events = session.setdefault("events", [])
            events.append(event)
            if len(events) > MAX_EVENTS:
                del events[: len(events) - MAX_EVENTS]
            if kind != "llm_token":
                self.save_session(session_id)
        for queue in list(self.subscribers.get(session_id, ())):
            queue.put_nowait(event)

    def subscribe(self, session_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue) -> None:
        self.subscribers.get(session_id, set()).discard(queue)

    def create_session(self, target_id: str, stack: str, extra: str, skill_ids: list[str]) -> dict[str, Any]:
        state = new_state(uuid.uuid4().hex[:12], target_id, stack, extra)
        state["active_skill_ids"] = skill_ids
        state["created_at"] = utcnow()
        target = self.targets.get(target_id, {})
        state["ssh_session"] = target.get("sshSession") or "default"
        state["appserver_target"] = target.get("appserverTarget") or ""
        state["package_prefix"] = target.get("packagePrefix") or ""
        state["startup_script_path"] = target.get("startupScript", "")
        state["host"] = target.get("host", "")
        self.sessions[state["session_id"]] = state
        self.save_session(state["session_id"])
        return state


STORE = Store()
