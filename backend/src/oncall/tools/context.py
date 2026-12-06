"""Execution scope passed to every diagnostic tool call."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ToolExecutionContext:
    project_id: UUID | None
    incident_id: UUID | None
    agent_run_id: UUID
    procedure_id: UUID | None = None
    procedure_version: int | None = None
    procedure_step_id: str | None = None
