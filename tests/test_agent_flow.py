"""End-to-end agent workflow against the simulated appserver-mcp: gates, ordering, cleanup."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest

os.environ["PULSE_DATA_DIR"] = tempfile.mkdtemp(prefix="pulse-test-")
os.environ["PULSE_SIMULATE"] = "true"
os.environ["PULSE_CAPTURE_SECONDS"] = "5"
for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "PULSE_API_TOKEN", "PULSE_AUTO_APPROVE_SNAPSHOTS"):
    os.environ.pop(key, None)

from backend.agent.graph import GATE_CAPTURE, GATE_CLEANUP, GATE_ENABLE, GATE_SIGNOFF  # noqa: E402
from backend.appserver.client import set_appserver  # noqa: E402
from backend.appserver.simulated import SimulatedAppServer  # noqa: E402
from backend.main import run_and_wait  # noqa: E402
from backend.store import STORE  # noqa: E402

STACK = """\
2026-12-07 10:15:02 ERROR [http-nio-8080-exec-7] request failed
org.springframework.web.util.NestedServletException: Request processing failed
\tat org.springframework.web.servlet.FrameworkServlet.processRequest(FrameworkServlet.java:1014)
\tat com.example.checkout.web.CheckoutController.pay(CheckoutController.java:31)
Caused by: java.lang.NullPointerException: Cannot invoke "String.length()" because "taxable" is null
\tat com.example.checkout.CheckoutSaga.capture(CheckoutSaga.java:18)
\tat com.example.checkout.CheckoutSaga.main(CheckoutSaga.java:9)
"""


def tools(sim: SimulatedAppServer) -> list[str]:
    return [name for name, _ in sim.calls]


def calls(sim: SimulatedAppServer, tool: str) -> list[dict]:
    return [args for name, args in sim.calls if name == tool]


class AgentFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = SimulatedAppServer()
        set_appserver(self.sim)
        self.addCleanup(set_appserver, None)

    def start(self, extra: str = "", stack: str = STACK) -> str:
        state = STORE.create_session("tomcat-checkout", stack, extra, [])
        asyncio.run(run_and_wait(state["session_id"]))
        return state["session_id"]

    def answer(self, sid: str, approved: bool = True) -> dict:
        asyncio.run(run_and_wait(sid, {"approved": approved}))
        return STORE.sessions[sid]

    def pending_kind(self, sid: str) -> str:
        return (STORE.sessions[sid].get("pending_human_approval") or {}).get("kind", "")

    def test_full_run_changes_nothing_before_each_approval_and_cleans_up(self) -> None:
        sid = self.start(extra="Only guest checkouts fail. api_key=sk-live-123456")
        s = STORE.sessions[sid]
        # Evidence first, then the enable preview. Nothing applied yet.
        self.assertEqual(self.pending_kind(sid), GATE_ENABLE)
        self.assertIn("127.0.0.1:5005", s["pending_human_approval"]["diff"])
        self.assertLess(tools(self.sim).index("appserver_exception_summary"), tools(self.sim).index("jdwp_enable"))
        self.assertTrue(all("plan_id" not in a for a in calls(self.sim, "jdwp_enable")))
        self.assertEqual(s["root_cause_exception"]["exception"], "java.lang.NullPointerException")
        self.assertEqual(s["breakpoint_candidates"][0], "com.example.checkout.CheckoutSaga:18")

        s = self.answer(sid)  # approve enable
        applied = [a for a in calls(self.sim, "jdwp_enable") if a.get("plan_id")]
        self.assertEqual(len(applied), 1)
        self.assertTrue(applied[0]["confirm"])
        self.assertIn("appserver_wait_healthy", tools(self.sim))
        self.assertEqual(self.pending_kind(sid), GATE_CAPTURE)
        self.assertNotIn("jdwp_attach", tools(self.sim))

        s = self.answer(sid)  # approve snapshots
        bps = calls(self.sim, "jdwp_set_breakpoint")
        self.assertTrue(bps and all(b["mode"] == "snapshot" for b in bps))
        self.assertEqual(bps[0]["location"], "com.example.checkout.CheckoutSaga:18")
        catch = calls(self.sim, "jdwp_catch_exception")[0]
        self.assertEqual((catch["exception_class"], catch["package_filter"]), ("java.lang.NullPointerException", "com.example.checkout"))
        self.assertLess(tools(self.sim).index("jdwp_wait_for_hits"), tools(self.sim).index("jdwp_clear_breakpoint"))
        locals_ = {i["name"]: i["value"] for i in s["captured_variables"][0]["locals"]}
        self.assertEqual(locals_["taxable"], "null")
        self.assertIn("taxable", s["root_cause_summary"])
        self.assertNotIn("sk-live-123456", s["root_cause_summary"])
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)

        s = self.answer(sid)  # sign off
        self.assertIn("jdwp_detach", tools(self.sim))
        self.assertEqual(s["debug_session"], "")
        self.assertEqual(self.pending_kind(sid), GATE_CLEANUP)
        self.assertTrue(self.sim.jdwp_on)

        s = self.answer(sid)  # approve disable
        self.assertFalse(self.sim.jdwp_on)
        self.assertEqual(s["status"], "success")
        self.assertIn("appserver_incident_report", tools(self.sim))
        self.assertTrue(s["incident_report"].startswith("# Incident report"))
        self.assertTrue(calls(self.sim, "appserver_incident_report")[0]["fix"])  # the diagnosis' next change
        self.assertTrue(s["events"][-1].get("final"))

    def test_rejecting_enable_still_diagnoses_without_touching_the_server(self) -> None:
        sid = self.start()
        s = self.answer(sid, approved=False)
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)
        self.assertNotIn("jdwp_attach", tools(self.sim))
        self.assertFalse(any(a.get("plan_id") for a in calls(self.sim, "jdwp_enable")))
        self.assertIn("rejected enabling JDWP", s["live_note"])
        self.assertIn("No live snapshot", s["root_cause_summary"])
        s = self.answer(sid)
        self.assertNotIn("jdwp_disable", tools(self.sim))  # Pulse enabled nothing, so nothing to undo
        self.assertEqual(s["status"], "success")

    def test_no_application_frame_never_offers_a_jdwp_restart(self) -> None:
        framework_only = (
            "java.lang.IllegalStateException: pool exhausted\n"
            "\tat org.apache.tomcat.jdbc.pool.ConnectionPool.borrow(ConnectionPool.java:700)\n"
            "\tat org.springframework.jdbc.core.JdbcTemplate.execute(JdbcTemplate.java:376)\n"
        )
        sid = self.start(stack=framework_only)
        s = STORE.sessions[sid]
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)
        self.assertNotIn("jdwp_enable", tools(self.sim))
        self.assertIn("nowhere to set a breakpoint", s["live_note"])

    def test_jdwp_already_on_skips_enable_and_offers_no_disable(self) -> None:
        self.sim.jdwp_on = True
        sid = self.start()
        self.assertEqual(self.pending_kind(sid), GATE_CAPTURE)
        self.answer(sid)
        self.answer(sid)
        self.assertNotIn("jdwp_disable", tools(self.sim))
        self.assertIn("jdwp_detach", tools(self.sim))
        self.assertTrue(self.sim.jdwp_on)

    def test_appserver_unavailable_still_streams_a_diagnosis(self) -> None:
        self.sim.fail["appserver_list_sessions"] = "❌ appserver-mcp call failed: FileNotFoundError"
        sid = self.start()
        s = STORE.sessions[sid]
        self.assertFalse(s["mcp_ok"])
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)
        self.assertIn("NullPointerException", s["root_cause_summary"])
        self.assertEqual(tools(self.sim), ["appserver_list_sessions"])

    def test_expired_plan_is_reapplied_only_when_the_new_preview_is_identical(self) -> None:
        sid = self.start()
        self.sim._plans.clear()  # the approved plan expired in appserver-mcp
        self.answer(sid)
        applied = [a["plan_id"] for a in calls(self.sim, "jdwp_enable") if a.get("plan_id")]
        self.assertEqual(len(applied), 2)  # first failed as unknown, second is the fresh identical plan
        self.assertTrue(self.sim.jdwp_on)

    def test_expired_plan_with_a_different_preview_is_not_applied(self) -> None:
        sid = self.start()
        self.sim._plans.clear()
        self.sim.port = 5006  # the fresh preview would pick another port
        s = self.answer(sid)
        self.assertFalse(self.sim.jdwp_on)
        self.assertIn("differs from what was approved", s["live_note"])
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)

    def test_auto_approve_snapshots_skips_only_the_capture_gate(self) -> None:
        os.environ["PULSE_AUTO_APPROVE_SNAPSHOTS"] = "true"
        self.addCleanup(os.environ.pop, "PULSE_AUTO_APPROVE_SNAPSHOTS", None)
        self.sim.jdwp_on = True
        sid = self.start()
        self.assertEqual(self.pending_kind(sid), GATE_SIGNOFF)
        self.assertIn("jdwp_wait_for_hits", tools(self.sim))


if __name__ == "__main__":
    unittest.main()
