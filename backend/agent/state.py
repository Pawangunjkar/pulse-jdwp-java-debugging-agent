"""LangGraph session state for a remote JDWP debug run."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langgraph.graph.message import add_messages


class DebugSessionState(TypedDict, total=False):
    session_id: str
    target_id: str
    status: str
    issue_stack_trace: str
    parsed_frames: list[dict[str, Any]]
    exception_chain: list[dict[str, Any]]
    root_cause_exception: dict[str, Any] | None
    breakpoint_candidates: list[str]
    extra_context: str
    active_skill_ids: list[str]
    skill_instructions: str
    skill_evidence_tools: list[str]
    # appserver-mcp addressing
    ssh_session: str
    appserver_target: str
    package_prefix: str
    mcp_ok: bool
    evidence: list[dict[str, str]]
    debug_plan: str
    jdwp_enabled: bool
    jdwp_enabled_by_pulse: bool
    debug_session: str
    live_note: str
    # kept for the console
    startup_script_path: str
    startup_script_text: str
    host: str
    runtime_family: str
    discovered_jdwp_port: int | None
    jdwp_connected: bool
    breakpoints: list[dict[str, Any]]
    captured_variables: list[dict[str, Any]]
    thread_dumps: list[str]
    pending_human_approval: dict[str, Any] | None
    approval: dict[str, Any] | None
    signed_off: bool
    messages: Annotated[list, add_messages]
    root_cause_summary: str
    incident_report: str
    source_snippet: str
    created_at: str
    events: list[dict[str, Any]]
    stepper: str


def new_state(session_id: str, target_id: str, stack: str, extra: str) -> DebugSessionState:
    return DebugSessionState(
        session_id=session_id,
        target_id=target_id,
        status="neutral",
        issue_stack_trace=stack,
        parsed_frames=[],
        exception_chain=[],
        root_cause_exception=None,
        breakpoint_candidates=[],
        extra_context=extra,
        active_skill_ids=[],
        skill_instructions="",
        skill_evidence_tools=[],
        ssh_session="default",
        appserver_target="",
        package_prefix="",
        mcp_ok=False,
        evidence=[],
        debug_plan="",
        jdwp_enabled=False,
        jdwp_enabled_by_pulse=False,
        debug_session="",
        live_note="",
        startup_script_path="",
        startup_script_text="",
        discovered_jdwp_port=None,
        jdwp_connected=False,
        breakpoints=[],
        captured_variables=[],
        thread_dumps=[],
        pending_human_approval=None,
        approval=None,
        signed_off=False,
        messages=[],
        root_cause_summary="",
        incident_report="",
        events=[],
        stepper="Stack Ingested",
    )
