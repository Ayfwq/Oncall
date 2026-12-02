from __future__ import annotations

from typing import Any, TypedDict


class OncallState(TypedDict, total=False):
    # Conversation region: durable identity and the bounded transcript view.
    run_id: str
    mode: str
    conversation_id: str
    incident_id: str | None
    project_id: str | None
    user_message: str
    channel: str
    intent: str
    route_confidence: float
    route_reason: str
    is_ops_related: bool
    requires_knowledge: bool
    requires_project: bool
    requires_incident: bool
    requires_realtime: bool
    clarification_question: str | None
    working_messages: list[dict[str, str]]
    conversation_summary: str | None

    # Workspace region: this run's goal, target, hypotheses, and scratch notes.
    workspace_revision: int
    goal: str
    fault_window: dict[str, Any] | None
    baseline_window: dict[str, Any] | None
    focus: list[str]
    constraints: list[str]
    todos: list[dict[str, Any]]
    scratchpad: list[dict[str, Any]]
    selected_scratchpad: list[dict[str, Any]]
    selected_evidence: list[dict[str, Any]]
    decisions: list[dict[str, Any]]

    # Memory region: selected reusable user/project guidance. Raw source data
    # remains in PostgreSQL, the profile store, or the RAG index.
    long_term_facts: list[dict[str, Any]]
    incident_memory: dict[str, Any]
    selected_memory_ids: list[str]
    selected_knowledge_refs: list[str]
    project_context: dict[str, Any] | None
    previous_diagnosis: dict[str, Any] | None
    incident_context: dict[str, Any] | None
    evidence: list[dict[str, Any]]
    hypotheses: list[str]
    # Control region: backend-owned authority, remaining budgets, and deadline.
    trigger: str
    trigger_id: str | None
    deadline_at: str | None
    pending_calls: list[dict[str, Any]]
    tool_calls_left: int
    reason_steps_left: int
    tool_calls_used: int
    tool_budget: int
    reason_loops: int
    reason_loop_budget: int
    called_tools: list[str]
    decision: dict[str, Any]
    pending_tool: dict[str, Any] | None
    current_tool_result: dict[str, Any] | None
    knowledge_refs: list[dict[str, Any]]
    knowledge_query: str | None
    knowledge_status: str
    knowledge_error: str | None
    knowledge_hits: list[dict[str, Any]]
    retrieved_citations: list[dict[str, Any]]
    used_citations: list[dict[str, Any]]
    citation_status: str
    allowed_tools: list[str]
    tool_plan: list[dict[str, Any]]
    answer_sources: list[dict[str, Any]]
    diagnosis: dict[str, Any] | None
    final_response: str | None
    force_notification: bool
    exhausted: bool
    stop_reason: str | None
    answer_status: str | None
