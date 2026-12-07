# PulseJDWP java-debugging-agent

Remote Java debugging agent and operator console. A LangGraph session reads a stack trace, finds the root-cause frame, gathers host evidence, and, only after an operator approves each step, enables loopback JDWP, captures snapshot breakpoints, and streams a diagnosis to the console. Every host action goes through [appserver-mcp](https://github.com/Pawangunjkar/appserver-mcp), so Pulse never opens SSH, edits a startup script or talks JDWP itself.

## Project

| | |
| --- | --- |
| Name | pulse-jdwp-java-debugging-agent |
| Owner | Pawan Gunjkar |
| Email | pawangunjkar@gmail.com |
| GitHub | Pawangunjkar |
| Runtime | Python 3.11+, FastAPI, LangGraph, React |

## Architecture

```mermaid
flowchart LR
  UI["PulseJDWP console"] --> API["FastAPI (loopback / token)"]
  API --> G["LangGraph java-debugging-agent"]
  G --> MCP["appserver-mcp (stdio)"]
  MCP --> SSH["SSH session"]
  SSH --> JVM["Tomcat, WebLogic, WebSphere, JBoss, Spring Boot"]
  G --> LLM["OpenAI, Gemini, or local diagnosis"]
  G --> DB["SQLite: sessions + checkpoints"]
  API --> SSE["SSE /api/sessions/id/stream"]
  SSE --> UI
```

## Session flow

| Step | appserver-mcp calls | Gate |
| --- | --- | --- |
| Stack ingested | none: the stack is parsed locally (cause chain, root-cause app frames first) | none |
| Evidence gathered | `appserver_describe`, plus each matched skill's evidence tools (`appserver_exception_summary`, `appserver_health_signals`, `appserver_thread_dump`, ...), `jdwp_status` | none |
| JDWP enabled | `jdwp_enable(restart_now=True)` preview, then the same plan with `plan_id` + `confirm` | **Startup Script & JDWP Port Injection**, skipped when JDWP is already on or the stack has no app frame to break on |
| Snapshot capture | `jdwp_attach`, `jdwp_set_breakpoint(mode="snapshot")`, `jdwp_catch_exception`, `jdwp_wait_for_hits`, `jdwp_clear_breakpoint` | **Live Snapshot Breakpoints** |
| Root cause synthesized | streamed diagnosis from stack, evidence, snapshots and source | **Root Cause & Remediation Sign-off** |
| Cleaned up | `jdwp_detach`; `jdwp_disable` preview and apply if Pulse enabled JDWP | **JDWP Cleanup** |
| Report | `appserver_incident_report(save=True)` | none |

A rejected gate never stops the diagnosis: the session continues without live data and says why. An expired plan is re-previewed and applied only when the new preview is identical to what the operator approved.

## Safety model

- **Snapshot breakpoints only.** Threads are never suspended; the console has Capture more, Threads and Detach, and the API refuses step, continue and print.
- **JDWP stays on loopback** (`127.0.0.1`), reached through appserver-mcp's SSH tunnel. Pulse offers to turn it off again at the end.
- **No change without a preview.** Every startup-script edit and restart is appserver-mcp's plan, shown verbatim at the gate.
- **API guard, no sign-in page.** Without `PULSE_API_TOKEN` the API answers loopback clients only and checks the Host header. With it, every `/api` call needs the Bearer token. Writes also need the `X-Pulse-Client` header, which a cross-site form cannot send.
- **Redaction.** appserver-mcp masks secret-looking values in snapshots, evidence and the report. Pulse masks the LLM prompt and the diagnosis again (password, token, secret, key, card numbers by Luhn, and more), operator text included, before anything leaves the machine.
- **Skills cannot run commands.** A skill's `evidence:` list may name only read-only appserver-mcp tools from a fixed list.

## Run

```bash
cd pulse-jdwp
uv sync
cp .env.example .env
uv run uvicorn backend.main:app --env-file .env --host 127.0.0.1 --port 8099
```

```bash
cd pulse-jdwp/frontend
npm install
npm run dev
```

Open http://127.0.0.1:5173. There is no sign-in screen.

With `PULSE_SIMULATE=true` (the default when `APPSERVER_MCP_COMMAND` is empty) the whole flow runs against a built-in simulator: no SSH host or JVM. Set `PULSE_SIMULATE=false` to drive `../appserver-mcp` (its `.venv`, `python -m appserver_mcp`), or point `APPSERVER_MCP_COMMAND`/`APPSERVER_MCP_ARGS` at another install. Each Application Target names the appserver-mcp SSH session and target it uses. `APPSERVER_ENABLE_DEBUG=true` is set for the child unless you set it yourself.

Sessions, targets and LangGraph checkpoints live in `data/pulse.sqlite` (`PULSE_DATA_DIR` to move it), so a session waiting at a gate resumes after a restart. An old `data/pulse-state.json` is imported once.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `APPSERVER_MCP_COMMAND` / `_ARGS` / `_CWD` | sibling `appserver-mcp` | How to start appserver-mcp. Args may be a JSON list or a shell string. |
| `PULSE_SIMULATE` | `true` without a command | Use the built-in simulator. |
| `PULSE_MAX_BREAKPOINTS` | `2` | Line breakpoints armed per capture (1–5). |
| `PULSE_HITS_PER_BREAKPOINT` | `3` | Hits recorded before a breakpoint retires itself (1–10). |
| `PULSE_CAPTURE_SECONDS` | `60` | How long one capture waits for the failing request (5–120). |
| `PULSE_AUTO_APPROVE_SNAPSHOTS` | `false` | Skip only the snapshot gate. |
| `PULSE_API_TOKEN` | empty | Require a Bearer token; the Vite proxy adds it. |
| `PULSE_DATA_DIR` | `./data` | SQLite location. |
| `OPENAI_API_KEY` / `GEMINI_API_KEY` | empty | LLM for the diagnosis; without either a local diagnosis is used. |
| `APP_PACKAGE_PREFIXES` | target's prefix | Packages that count as application code. |

## Tests

```bash
uv run python -m unittest discover -s tests
```

`tests/test_agent_flow.py` runs the whole graph against the simulator; `tests/test_appserver_contract.py` starts the real appserver-mcp over stdio and checks that Pulse parses its output.

The sample under `samples/checkout` is the standalone Java application used to verify Tomcat, WebLogic, and WebSphere startup-script discovery.
