"""Offline stand-in for appserver-mcp: same tool names, same text format, no host or JVM.

Used when PULSE_SIMULATE=true (demos, screenshots, tests). It keeps a little state
(JDWP on/off, open debug session, armed breakpoints) so the workflow behaves as it
would against a real server, and records every call for tests.
"""

from __future__ import annotations

import itertools
import re
from typing import Any

from backend.parsers.stacktrace import analyze_stack

_SIM_LOCALS = [("taxable", "null"), ("orderId", "8c2e-demo"), ("cardNumber", "***")]


class SimulatedAppServer:
    simulated = True

    def __init__(self, jdwp_on: bool = False) -> None:
        self.jdwp_on = jdwp_on
        self.port = 5005
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.debug_session = ""
        self.breakpoints: list[str] = []
        self.last_stack = ""
        self._ids = itertools.count(1)
        self._plans: dict[str, str] = {}
        self.fail: dict[str, str] = {}  # tool -> forced output (tests)

    async def close(self) -> None:
        return None

    def _plan(self, tool: str) -> str:
        pid = f"sim{next(self._ids):04d}"
        self._plans[pid] = tool
        return pid

    def _apply(self, tool: str, args: dict[str, Any]) -> str | None:
        pid = str(args.get("plan_id") or "")
        if not pid:
            return None
        if not args.get("confirm"):
            return "❌ confirm=true is required to apply a plan."
        if self._plans.pop(pid, None) != tool:
            return f"❌ Unknown plan_id '{pid}'. Run {tool} without plan_id to generate a new preview."
        return ""

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float = 120.0) -> str:
        args = dict(arguments)
        self.calls.append((tool, args))
        if tool in self.fail:
            return self.fail[tool]
        target = args.get("target") or "app1"
        handler = getattr(self, "_" + tool, None)
        if handler is None:
            return f"ℹ️ {tool} is not simulated."
        return handler(target, args)

    # -- sessions and evidence ------------------------------------------------
    def _appserver_connect(self, target: str, args: dict[str, Any]) -> str:
        return f"✅ Connected session '{args.get('session_name', 'default')}' (simulated)."

    def _appserver_list_sessions(self, target: str, args: dict[str, Any]) -> str:
        return "📡 Active SSH Sessions:\n  🟢 default: sim@sim-host:22 (simulated)"

    def _appserver_describe(self, target: str, args: dict[str, Any]) -> str:
        return f"☕ {target} (tomcat, PID 4242, owner tomcat)\n  • Java: 17.0.9 (hotspot)\n  • Home: /opt/tomcat (simulated)"

    def _appserver_exception_summary(self, target: str, args: dict[str, Any]) -> str:
        return (
            f"🧨 Exception Summary for {target} [main] — last 60 min (simulated)\n\n"
            "[1] 14x | java.lang.NullPointerException | Application bug\n"
            "    First/Last: 09:02:11 → 10:14:58\n"
            "    First app frame: com.example.checkout.CheckoutSaga.capture(CheckoutSaga.java:18)"
        )

    def _appserver_health_signals(self, target: str, args: dict[str, Any]) -> str:
        return f"🩺 Health signals for {target}: no stuck threads, no OOM, no pool exhaustion in the last 60 min (simulated)."

    def _jvm_thread_dump(self, target: str, args: dict[str, Any]) -> str:
        return f"🧵 Thread dump for {target}: 42 threads, 0 deadlocks, 3 BLOCKED (simulated)."

    def _jvm_hot_threads(self, target: str, args: dict[str, Any]) -> str:
        return f"🔥 Hot threads for {target}: top thread 3% CPU (simulated)."

    # -- JDWP lifecycle -------------------------------------------------------
    def _jdwp_status(self, target: str, args: dict[str, Any]) -> str:
        if not self.jdwp_on:
            return f"🔌 JDWP Status for {target} (PID 4242): OFF\n  • Next: call jdwp_enable(target=...)."
        return (
            f"🔌 JDWP Status for {target} (PID 4242): ENABLED\n"
            f"  • Address: 127.0.0.1:{self.port} (port {self.port}, bind=loopback)"
        )

    def _jdwp_enable(self, target: str, args: dict[str, Any]) -> str:
        applied = self._apply("jdwp_enable", args)
        if applied:
            return applied
        if applied == "":
            self.jdwp_on = True
            return (
                f"✅ Loopback JDWP enabled in config for {target} (port {self.port}):\n"
                "  • Changed: /opt/tomcat/bin/setenv.sh\n  • Backups: /opt/tomcat/bin/setenv.sh.bak-sim\n\n"
                "✅ Restart completed (simulated)."
            )
        if self.jdwp_on:
            return f"❌ JDWP is already configured on {target}."
        pid = self._plan("jdwp_enable")
        return (
            f"📝 Enable JDWP Plan for {target} (tomcat, PID 4242):\n"
            f"  • Flag: -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{self.port}\n"
            "  ⚠️ SECURITY NOTE: JDWP has NO authentication. This server binds 127.0.0.1 only and connects via SSH tunnel.\n\n"
            "--- /opt/tomcat/bin/setenv.sh\n+++ /opt/tomcat/bin/setenv.sh\n"
            f"+CATALINA_OPTS=\"$CATALINA_OPTS -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{self.port}\"\n\n"
            "  • Chained restart: /opt/tomcat/bin/shutdown.sh ; /opt/tomcat/bin/startup.sh\n\n"
            f"plan_id: `{pid}`\nTo apply, call jdwp_enable again with plan_id='{pid}' and confirm=true after the user approves."
        )

    def _jdwp_disable(self, target: str, args: dict[str, Any]) -> str:
        applied = self._apply("jdwp_disable", args)
        if applied:
            return applied
        if applied == "":
            self.jdwp_on = False
            return f"✅ Removed appserver-mcp JDWP configuration for {target}:\n  • Changed: /opt/tomcat/bin/setenv.sh\n\n✅ Restart completed (simulated)."
        pid = self._plan("jdwp_disable")
        return (
            f"📝 Disable JDWP Plan for {target} (tomcat, PID 4242):\n\n"
            "--- /opt/tomcat/bin/setenv.sh\n+++ /opt/tomcat/bin/setenv.sh\n"
            f"-CATALINA_OPTS=\"$CATALINA_OPTS -agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{self.port}\"\n\n"
            "  • Chained restart: /opt/tomcat/bin/shutdown.sh ; /opt/tomcat/bin/startup.sh\n\n"
            f"plan_id: `{pid}`\nTo apply, call jdwp_disable again with plan_id='{pid}' and confirm=true after the user approves."
        )

    def _appserver_wait_healthy(self, target: str, args: dict[str, Any]) -> str:
        return f"✅ {target} is healthy (PID 4243, ports 8080, startup marker found; simulated)."

    def _jdwp_attach(self, target: str, args: dict[str, Any]) -> str:
        if not self.jdwp_on:
            return f"❌ JDWP is not enabled on {target}. Run jdwp_enable and restart first."
        self.debug_session = f"dbg-sim{next(self._ids):03d}"
        return (
            f"✅ Attached to {target} via SSH tunnel!\n  • debug_session: `{self.debug_session}`\n"
            "  • Target VM: OpenJDK 64-Bit Server VM (17.0.9)\n  • Threads: 42"
        )

    def _jdwp_plan_from_stacktrace(self, target: str, args: dict[str, Any]) -> str:
        self.last_stack = str(args.get("stack_trace") or "")
        a = analyze_stack(self.last_stack, [])
        root = a["root"] or {}
        lines = ["🧭 Debug plan from stack trace (simulated)", f"Root cause: {root.get('exception', '?')}"]
        lines += [f"  {i}. {loc}" for i, loc in enumerate(a["candidates"][:3], start=1)]
        return "\n".join(lines)

    def _jdwp_set_breakpoint(self, target: str, args: dict[str, Any]) -> str:
        if args.get("debug_session") != self.debug_session:
            return f"❌ Unknown or closed debug_session '{args.get('debug_session')}'. Call jdwp_attach first."
        if args.get("mode", "snapshot") != "snapshot":
            return "❌ Suspend-mode breakpoints require APPSERVER_ALLOW_SUSPEND=true. Use mode='snapshot' instead."
        self.breakpoints.append(str(args.get("location")))
        return f"✅ Breakpoint armed (bp-{len(self.breakpoints)}):\n  • Location: {args.get('location')}\n  • Mode: snapshot"

    def _jdwp_catch_exception(self, target: str, args: dict[str, Any]) -> str:
        if args.get("debug_session") != self.debug_session:
            return "❌ Unknown or closed debug_session."
        self.breakpoints.append("catch:" + str(args.get("exception_class")))
        return f"✅ Exception snapshot catch armed (bp-{len(self.breakpoints)}):\n  • Exception: {args.get('exception_class')}"

    def _jdwp_wait_for_hits(self, target: str, args: dict[str, Any]) -> str:
        if args.get("debug_session") != self.debug_session:
            return "❌ Unknown or closed debug_session."
        loc = next((b for b in self.breakpoints if not b.startswith("catch:")), "")
        if not loc:
            return f"ℹ️ No breakpoint hits arrived within {args.get('timeout_seconds', 30)}s on {self.debug_session}."
        cls, line = loc.rsplit(":", 1)
        method = "capture"
        m = re.search(re.escape(cls) + r"\.([\w$<>]+)\([^:)]*:" + line + r"\)", self.last_stack)
        if m:
            method = m.group(1)
        short = cls.rsplit(".", 1)[-1]
        rows = "\n".join(f'      {n} = "{v}"' for n, v in _SIM_LOCALS)
        return (
            "🎯 HIT [bp-1]\n  • Thread: http-nio-8080-exec-7\n"
            f"  • Location: {cls}.{method}({short}.java:{line})\n"
            f"  • Locals (frame 0):\n{rows}\n"
            f"  • Stack:\n      at {cls}.{method}({short}.java:{line})"
        )

    def _jdwp_clear_breakpoint(self, target: str, args: dict[str, Any]) -> str:
        n = len(self.breakpoints)
        self.breakpoints.clear()
        return f"✅ Cleared {n} breakpoint(s) on {self.debug_session}."

    def _jdwp_threads(self, target: str, args: dict[str, Any]) -> str:
        return "🧵 Threads (simulated):\n  • main RUNNING\n  • http-nio-8080-exec-7 RUNNING"

    def _jdwp_detach(self, target: str, args: dict[str, Any]) -> str:
        if not self.debug_session or args.get("debug_session") not in ("", self.debug_session):
            return f"⚠️ No active debug session named '{args.get('debug_session')}'."
        sid, self.debug_session = self.debug_session, ""
        self.breakpoints.clear()
        return f"✅ Detached JDWP session '{sid}'."

    def _appserver_incident_report(self, target: str, args: dict[str, Any]) -> str:
        return (
            f"# Incident report: {target}\n\n## Root cause\n\n{args.get('root_cause') or '_Not stated._'}\n\n"
            f"## Fix / next action\n\n{args.get('fix') or '_Not stated._'}\n\n(simulated)\n"
        )
