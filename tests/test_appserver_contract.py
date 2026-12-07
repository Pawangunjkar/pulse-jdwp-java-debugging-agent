"""Contract with the real appserver-mcp next to this repo: start it over stdio and read its outputs.

Skipped when ../appserver-mcp/.venv is missing. No SSH host is needed.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("PULSE_DATA_DIR", tempfile.mkdtemp(prefix="pulse-test-"))

from backend.appserver.client import StdioAppServer, failed, parse_snapshots  # noqa: E402

APPSERVER = Path(__file__).resolve().parents[2] / "appserver-mcp"
PY = APPSERVER / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

STACK = """java.lang.IllegalStateException: wrapper
\tat com.example.checkout.web.Api.call(Api.java:12)
Caused by: java.lang.NullPointerException: x
\tat com.example.checkout.CheckoutSaga.capture(CheckoutSaga.java:18)
"""


@unittest.skipUnless(PY.is_file(), "appserver-mcp venv not found")
class AppServerContractTests(unittest.TestCase):
    def test_tools_answer_over_stdio(self) -> None:
        for var in ("APPSERVER_MCP_COMMAND", "APPSERVER_MCP_ARGS", "SSH_HOST"):
            os.environ.pop(var, None)
        os.environ["APPSERVER_CACHE_DIR"] = tempfile.mkdtemp(prefix="appserver-cache-")

        async def run() -> tuple[str, str]:
            client = StdioAppServer()
            try:
                sessions = await client.call("appserver_list_sessions", {})
                plan = await client.call("jdwp_plan_from_stacktrace", {"stack_trace": STACK})
                return sessions, plan
            finally:
                await client.close()

        sessions, plan = asyncio.run(run())
        self.assertFalse(failed(sessions))
        self.assertIn("No active sessions", sessions)
        self.assertIn("Root cause: java.lang.NullPointerException", plan)
        self.assertIn("com.example.checkout.CheckoutSaga:18", plan)
        self.assertIn("debug_null_pointer", plan)

    def test_snapshot_text_format_matches_parser(self) -> None:
        code = (
            "from appserver_mcp.jdwp.helper import format_snapshot\n"
            "print(format_snapshot({'event':'hit','bp_id':'bp1','thread':'exec-7',"
            "'location':{'class':'com.x.Saga','method':'capture','source':'Saga.java','line':18},"
            "'locals':[{'name':'taxable','value':'null'},{'name':'password','value':'pw'}],"
            "'this_fields':[{'name':'total','value':'12.50'}],"
            "'frames':['com.x.Saga.capture(Saga.java:18)','com.x.Saga.main(Saga.java:9)']}))\n"
        )
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        out = subprocess.run([str(PY), "-c", code], capture_output=True, text=True, encoding="utf-8", cwd=str(APPSERVER), env=env, check=True).stdout
        snaps = parse_snapshots(out)
        self.assertEqual(len(snaps), 1)
        s = snaps[0]
        self.assertEqual(s["thread"], "exec-7")
        self.assertEqual(s["location"], "com.x.Saga.capture(Saga.java:18)")
        self.assertEqual({i["name"]: i["value"] for i in s["locals"]}, {"taxable": "null", "password": "***"})
        self.assertEqual(s["fields"], [{"name": "total", "value": "12.50"}])
        self.assertEqual(s["frames"], ["com.x.Saga.capture(Saga.java:18)", "com.x.Saga.main(Saga.java:9)"])


if __name__ == "__main__":
    unittest.main()
