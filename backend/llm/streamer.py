"""Diagnosis streaming for OpenAI-compatible endpoints, Gemini, or a local fallback.

The prompt carries everything the agent learned: the exception chain and root cause,
the operator's extra context, the evidence from appserver-mcp, the snapshot locals and
fields, and the source around the stop. All of it is redacted before it is sent.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

from backend.redact import redact_locals, redact_text

SYSTEM = (
    "You are a senior Java engineer diagnosing a production exception from evidence. "
    "Use only the facts given. Name the variable, field or input that caused the failure, the class, "
    "method and line, and where the bad value came from. Mark each claim as confirmed (seen in a snapshot "
    "or log) or inferred. Then give the smallest safe fix. Never invent values that were not captured."
)

MAX_STACK_LINES = 80
MAX_EVIDENCE_CHARS = 3000


def _snapshot_lines(state: dict) -> list[str]:
    lines: list[str] = []
    for block in state.get("captured_variables") or []:
        where = block.get("location") or ""
        lines.append(f"- thread {block.get('threadId', '?')}" + (f" at {where}" if where else ""))
        for item in redact_locals(block.get("locals")):
            lines.append(f"    local {item.get('name')} = {item.get('value')}")
        for item in redact_locals(block.get("fields")):
            lines.append(f"    this.{item.get('name')} = {item.get('value')}")
    return lines


def build_prompt(state: dict) -> str:
    """The user message for the LLM. Redacted as a whole before it leaves the process."""
    parts: list[str] = []
    chain = state.get("exception_chain") or []
    root = state.get("root_cause_exception") or {}
    if chain:
        parts.append("## Exception chain")
        for link in chain:
            label = {"thrown": "Thrown", "caused_by": "Caused by", "suppressed": "Suppressed"}.get(link.get("kind"), "")
            parts.append(f"- {label}: {link.get('exception')}: {link.get('message', '')}".rstrip(": "))
        if root:
            parts.append(f"Root cause: {root.get('exception')}: {root.get('message', '')}".rstrip(": "))
    stack = "\n".join((state.get("issue_stack_trace") or "").splitlines()[:MAX_STACK_LINES])
    if stack:
        parts += ["", "## Stack trace", stack]
    owned = [f for f in state.get("parsed_frames") or [] if f.get("applicationFrame")][:5]
    if owned:
        parts += ["", "## Application frames (root cause first)"]
        parts += [f"- {f['className']}.{f['method']}({f.get('file', '')}:{f.get('line')})" for f in owned]
    if (state.get("extra_context") or "").strip():
        parts += ["", "## Context from the operator", state["extra_context"].strip()]
    for item in state.get("evidence") or []:
        parts += ["", f"## Evidence: {item.get('tool')}", (item.get("output") or "")[:MAX_EVIDENCE_CHARS]]
    snaps = _snapshot_lines(state)
    parts += ["", "## Live snapshots (JDWP, threads were not suspended)"]
    parts += snaps or [f"- none captured. {state.get('live_note') or ''}".rstrip()]
    if state.get("source_snippet"):
        parts += ["", "## Source around the stop", state["source_snippet"]]
    return redact_text("\n".join(parts))


def system_prompt(state: dict) -> str:
    extra = (state.get("skill_instructions") or "").strip()
    return SYSTEM + (f"\n\nPlaybook guidance:\n{extra}" if extra else "")


def _local_diagnosis(state: dict) -> str:
    """Deterministic summary when no LLM key is set, built only from captured facts."""
    root = state.get("root_cause_exception") or {}
    owned = [f for f in state.get("parsed_frames") or [] if f.get("applicationFrame")]
    top = owned[0] if owned else {}
    where = f"{top.get('className', 'unknown')}.{top.get('method', '?')}:{top.get('line', '?')}" if top else "no application frame"
    out = [f"Root cause: {root.get('exception', 'unknown exception')}" + (f" ({root['message']})" if root.get("message") else "") + f" at {where} (confirmed from the stack)."]
    nulls = [
        item.get("name")
        for block in state.get("captured_variables") or []
        for item in (block.get("locals") or []) + (block.get("fields") or [])
        if str(item.get("value")) == "null"
    ]
    if nulls:
        out.append(f"Snapshot at that line shows null: {', '.join(dict.fromkeys(nulls))} (confirmed).")
    elif state.get("captured_variables"):
        out.append("A snapshot was captured but no local or field was null there; look one frame up (inferred).")
    else:
        out.append(f"No live snapshot was captured. {state.get('live_note') or ''}".strip())
    for item in state.get("evidence") or []:
        first = next((line for line in (item.get("output") or "").splitlines() if line.strip()), "")
        if first:
            out.append(f"{item.get('tool')}: {first.strip()[:200]}")
    if (state.get("extra_context") or "").strip():
        out.append(f"Operator context: {state['extra_context'].strip()[:300]}")
    out.append("Next change: guard or initialise the value named above before that line, then reproduce the request to confirm.")
    return redact_text("\n".join(out))


async def stream_text(text: str) -> AsyncIterator[str]:
    word = ""
    for char in text:
        word += char
        if char in " \n":
            yield word
            word = ""
            await asyncio.sleep(0.01)
    if word:
        yield word


async def stream_diagnosis(state: dict) -> AsyncIterator[str]:
    if os.environ.get("OPENAI_API_KEY"):
        async for token in _openai(state):
            yield token
        return
    if os.environ.get("GEMINI_API_KEY"):
        async for token in _gemini(state):
            yield token
        return
    async for token in stream_text(_local_diagnosis(state)):
        yield token


async def _openai(state: dict) -> AsyncIterator[str]:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], base_url=os.environ.get("OPENAI_BASE_URL") or None)
    stream = await client.chat.completions.create(
        model=os.environ.get("OPENAI_MODEL", "gpt-4.1-mini"),
        stream=True,
        messages=[
            {"role": "system", "content": system_prompt(state)},
            {"role": "user", "content": build_prompt(state)},
        ],
    )
    async for chunk in stream:
        delta = chunk.choices[0].delta.content or "" if chunk.choices else ""
        if delta:
            yield delta


async def _gemini(state: dict) -> AsyncIterator[str]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    stream = await client.aio.models.generate_content_stream(
        model=os.environ.get("GEMINI_MODEL", "gemini-2.0-flash"),
        contents=build_prompt(state),
        config=types.GenerateContentConfig(system_instruction=system_prompt(state)),
    )
    async for chunk in stream:
        text = getattr(chunk, "text", "") or ""
        if text:
            yield text
