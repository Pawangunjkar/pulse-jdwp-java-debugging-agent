"""Parser, redaction, prompt, skills, source lookup, output parsing and the API guard."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("PULSE_DATA_DIR", tempfile.mkdtemp(prefix="pulse-test-"))
os.environ.setdefault("PULSE_SIMULATE", "true")

from backend.appserver.client import debug_session_from, jdwp_state, parse_snapshots, plan_id_from, preview_body  # noqa: E402
from backend.llm.streamer import build_prompt  # noqa: E402
from backend.parsers.stacktrace import analyze_stack  # noqa: E402
from backend.redact import redact_locals, redact_text  # noqa: E402
from backend.skills.registry import delete_skill, list_skills, match_skills  # noqa: E402
from backend.sources import source_snippet  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "checkout"

WRAPPED = """\
org.springframework.web.util.NestedServletException: Request processing failed
\tat org.springframework.web.servlet.FrameworkServlet.processRequest(FrameworkServlet.java:1014)
\tat com.acme.web.OrderController$$EnhancerBySpringCGLIB$$1a2b.place(<generated>)
\tat com.acme.web.OrderController.place(OrderController.java:31)
Caused by: java.lang.IllegalStateException: order failed
\tat com.acme.service.OrderService.place(OrderService.java:58)
\t... 40 more
Caused by: java.lang.NullPointerException: "customer" is null
\tat java.base/java.util.Objects.requireNonNull(Objects.java:233)
\tat app//com.acme.service.PricingService.discount(PricingService.java:42)
\tat com.acme.util.Native.call(Native Method)
"""


class ParserTests(unittest.TestCase):
    def test_root_cause_frames_rank_first(self) -> None:
        a = analyze_stack(WRAPPED, ["com.acme"])
        self.assertEqual([c["kind"] for c in a["chain"]], ["thrown", "caused_by", "caused_by"])
        self.assertEqual(a["root"]["exception"], "java.lang.NullPointerException")
        self.assertEqual(
            a["candidates"],
            ["com.acme.service.PricingService:42", "com.acme.service.OrderService:58", "com.acme.web.OrderController:31"],
        )
        top = a["frames"][0]
        self.assertTrue(top["inRootCause"] and top["applicationFrame"])

    def test_frames_without_header(self) -> None:
        a = analyze_stack("at com.x.A.b(A.java:3)\n", ["com.x"])
        self.assertEqual(a["candidates"], ["com.x.A:3"])


class RedactionTests(unittest.TestCase):
    def test_values_and_names(self) -> None:
        text = redact_text(
            "password=hunter2 card 4111 1111 1111 1111 Authorization: Bearer abcdefghijkl "
            "jdbc:postgresql://app:pw123@db/x company=acme at a.PasswordEncoder.encode(PasswordEncoder.java:42)"
        )
        for secret in ("hunter2", "4111 1111 1111 1111", "abcdefghijkl", "pw123"):
            self.assertNotIn(secret, text)
        self.assertIn("company=acme", text)
        self.assertIn("PasswordEncoder.java:42", text)
        cleaned = {i["name"]: i["value"] for i in redact_locals([
            {"name": "password", "value": "s"}, {"name": "cardPan", "value": "1"},
            {"name": "company", "value": "acme"}, {"name": "note", "value": "token=abc123"},
        ])}
        self.assertEqual(cleaned["password"], "***")
        self.assertEqual(cleaned["cardPan"], "***")
        self.assertEqual(cleaned["company"], "acme")
        self.assertNotIn("abc123", cleaned["note"])

    def test_prompt_has_context_evidence_snapshots_and_is_redacted(self) -> None:
        a = analyze_stack(WRAPPED, ["com.acme"])
        prompt = build_prompt({
            "exception_chain": a["chain"], "root_cause_exception": a["root"], "parsed_frames": a["frames"],
            "issue_stack_trace": WRAPPED,
            "extra_context": "Only guest users. db password=letmein",
            "evidence": [{"tool": "appserver_exception_summary", "output": "14x NullPointerException"}],
            "captured_variables": [{"threadId": "exec-7", "location": "PricingService.discount", "locals": [
                {"name": "customer", "value": "null"}, {"name": "apiKey", "value": "sk-123"}]}],
        })
        self.assertIn("Root cause: java.lang.NullPointerException", prompt)
        self.assertIn("Only guest users", prompt)
        self.assertIn("14x NullPointerException", prompt)
        self.assertIn("local customer = null", prompt)
        self.assertNotIn("letmein", prompt)
        self.assertNotIn("sk-123", prompt)


class SkillAndSourceTests(unittest.TestCase):
    def test_skills_list_evidence_tools_and_playbooks(self) -> None:
        skills = {s["id"]: s for s in list_skills()}
        self.assertEqual(skills["jvm-deadlock-thread-analyzer"]["evidenceTools"], ["jvm_thread_dump", "jvm_hot_threads"])
        self.assertEqual(skills["npe-root-cause-tracer"]["playbook"], "debug_null_pointer")
        self.assertEqual([s["id"] for s in match_skills("UnexpectedRollbackException", [])], ["spring-boot-tx-debugger"])

    def test_delete_skill_rejects_paths(self) -> None:
        self.assertFalse(delete_skill("..\\..\\README"))
        self.assertFalse(delete_skill("../README"))
        self.assertTrue((ROOT / "README.md").is_file())

    def test_source_snippet(self) -> None:
        snippet = source_snippet(str(SAMPLE / "src"), "CheckoutSaga.java", 18)
        self.assertIn("18:", snippet)
        self.assertIn("taxable.length", snippet)
        self.assertEqual(source_snippet(str(SAMPLE / "src"), "../../../README.md", 1), "")


class OutputParsingTests(unittest.TestCase):
    def test_reads_appserver_mcp_outputs(self) -> None:
        preview = "📝 Enable JDWP Plan\n--- a\n+++ b\n\nplan_id: `Ab12Cd34`\nTo apply, call jdwp_enable again with plan_id='Ab12Cd34' and confirm=true after the user approves."
        self.assertEqual(plan_id_from(preview), "Ab12Cd34")
        self.assertEqual(preview_body(preview), "📝 Enable JDWP Plan\n--- a\n+++ b")
        self.assertEqual(debug_session_from("✅ Attached\n  • debug_session: `dbg-1a2b3c`\n"), "dbg-1a2b3c")
        self.assertEqual(jdwp_state("🔌 JDWP Status for app1 (PID 9): ENABLED\n  • Address: 127.0.0.1:5005 (port 5005, bind=loopback)"), (True, 5005))
        self.assertEqual(jdwp_state("🔌 JDWP Status for app1 (PID 9): OFF\n")[0], False)


class ApiGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient

        from backend.main import app

        self.client = TestClient(app)
        self.addCleanup(os.environ.pop, "PULSE_API_TOKEN", None)

    def test_remote_client_without_token_is_refused(self) -> None:
        os.environ.pop("PULSE_API_TOKEN", None)
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/api/sessions").status_code, 403)  # TestClient is not loopback

    def test_token_and_write_header(self) -> None:
        os.environ["PULSE_API_TOKEN"] = "t0ken-for-tests"
        self.assertEqual(self.client.get("/api/sessions").status_code, 401)
        auth = {"Authorization": "Bearer t0ken-for-tests"}
        self.assertEqual(self.client.get("/api/sessions", headers=auth).status_code, 200)
        self.assertEqual(self.client.patch("/api/sessions/npe-214", json={"extraContext": "x"}, headers=auth).status_code, 403)
        ok = self.client.patch("/api/sessions/npe-214", json={"extraContext": "x"}, headers={**auth, "X-Pulse-Client": "console"})
        self.assertEqual(ok.status_code, 200)
        step = self.client.post("/api/sessions/npe-214/debug", json={"action": "step"}, headers={**auth, "X-Pulse-Client": "console"})
        self.assertEqual(step.status_code, 400)
        self.assertIn("snapshot breakpoints", step.json()["detail"])
        empty = self.client.post("/api/sessions", json={"targetId": "tomcat-checkout", "stack": "  "},
                                 headers={**auth, "X-Pulse-Client": "console"})
        self.assertEqual(empty.status_code, 400)


class StreamFanOutTests(unittest.TestCase):
    def test_every_open_stream_gets_each_event_and_closed_ones_none(self):
        from backend.store import STORE

        sid = next(iter(STORE.sessions))
        first, second = STORE.subscribe(sid), STORE.subscribe(sid)
        closed = STORE.subscribe(sid)
        STORE.unsubscribe(sid, closed)
        STORE.emit(sid, "lifecycle_step", detail="fan-out check")
        try:
            self.assertEqual(first.get_nowait()["detail"], "fan-out check")
            self.assertEqual(second.get_nowait()["detail"], "fan-out check")
            self.assertTrue(closed.empty())
        finally:
            STORE.unsubscribe(sid, first)
            STORE.unsubscribe(sid, second)


if __name__ == "__main__":
    unittest.main()
