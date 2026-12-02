from uuid import uuid4

import pytest
from oncall.agent.graph import OncallGraphRuntime


@pytest.mark.asyncio
async def test_tool_usage_is_attributed_only_to_a_selected_matching_sop_step():
    procedure_id = uuid4()
    events = []
    runtime = OncallGraphRuntime(None, emit=lambda event, data: events.append((event, data)))
    base = {
        "incident_id": str(uuid4()),
        "allowed_tools": ["search_logs"],
        "tool_calls_used": 0,
        "tool_budget": 5,
        "called_tools": [],
        "incident_memory": {
            "procedures": [
                {
                    "procedure_id": str(procedure_id),
                    "procedure_version": 3,
                    "steps": [
                        {"step_id": "step_1", "tool": "search_logs"},
                        {"step_id": "step_2", "tool": "search_slow_sql_logs"},
                    ],
                }
            ]
        },
        "decision": {
            "action": "tool",
            "tool_name": "search_logs",
            "tool_args": {"query": "timeout"},
            "procedure_id": str(procedure_id),
            "procedure_version": 3,
            "procedure_step_id": "step_1",
        },
    }

    accepted = await runtime.guard_tools(base)
    assert accepted["pending_tool"]["procedure_id"] == str(procedure_id)
    assert accepted["pending_tool"]["procedure_version"] == 3
    assert accepted["pending_tool"]["procedure_step_id"] == "step_1"

    rejected = await runtime.guard_tools(
        {
            **base,
            "decision": {**base["decision"], "procedure_step_id": "step_2"},
        }
    )
    assert "procedure_id" not in rejected["pending_tool"]
    assert events[-1][0] == "procedure_attribution_rejected"
