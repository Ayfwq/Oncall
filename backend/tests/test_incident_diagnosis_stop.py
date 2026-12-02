import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from oncall.agent.diagnostic_evidence import correlated_sql_sample
from oncall.agent.graph import OncallGraphRuntime
from oncall.domain.schemas import AgentDecision


def test_latency_evidence_needs_same_request_and_synchronous_sql():
    stamp = "2026-12-02T02:02:00+00:00"
    window = {"start": "2026-12-02T02:00:00Z", "end": "2026-12-02T02:05:00Z"}
    sql = {"request_id": "req-77", "timestamp": stamp, "duration_ms": 1800}
    observations = [
        {
            "ok": True,
            "evidence_id": "metrics",
            "source_tool": "query_metric_history",
            "data": {
                "route": "/orders",
                "series": [
                    {
                        "metric": "app.http.p95_ms",
                        "result": [
                            {"values": [[datetime.fromisoformat(stamp).timestamp(), "2400"]]},
                        ],
                    }
                ],
            },
        },
        {
            "ok": True,
            "evidence_id": "logs",
            "source_tool": "search_logs",
            "data": {
                "lines": [
                    {
                        "line": f"{stamp} "
                        + '{"event":"request","route":"/orders","request_id":"req-91","elapsed_ms":2100}'
                    },
                ]
            },
        },
        {
            "ok": True,
            "evidence_id": "sql",
            "source_tool": "search_slow_sql_logs",
            "data": {"records": [sql]},
        },
    ]
    assert correlated_sql_sample(observations, "/orders", window) is None
    sql["request_id"] = "req-91"
    assert correlated_sql_sample(observations, "/orders", window) is None
    sql["synchronous"] = True
    assert correlated_sql_sample(observations, "/orders", window) == {
        "request_id": "req-91",
        "request_ms": 2100,
        "sql_ms": 1800,
        "evidence_ids": ["logs", "sql"],
    }


@pytest.mark.asyncio
async def test_last_tool_result_can_still_be_used_for_final_answer():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.model = AsyncMock()
    runtime._prepare_context = AsyncMock(return_value={"evidence": [{"summary": "req-91 SQL"}]})
    runtime.model.decide.return_value = AgentDecision(action="final", answer="Matched SQL sample")
    state = {"tool_budget": 1, "tool_calls_used": 1, "evidence": [{"summary": "req-91 SQL"}]}
    result = await runtime.reason(state)
    assert result["decision"]["answer"] == "Matched SQL sample"
    runtime.model.decide.assert_awaited_once_with({"evidence": state["evidence"]})


@pytest.mark.asyncio
async def test_tool_budget_prevents_an_additional_query():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    result = await runtime.guard_tools(
        {
            "decision": {"tool_name": "search_logs"},
            "allowed_tools": ["search_logs"],
            "tool_calls_used": 1,
            "tool_budget": 1,
        }
    )
    assert result["pending_tool"] is None
    assert result["stop_reason"] == "tool_budget"


def test_invalid_deadline_fails_closed_and_naive_deadline_is_utc():
    assert OncallGraphRuntime._remaining_seconds({"deadline_at": "not-a-date"}) == 0
    assert OncallGraphRuntime._remaining_seconds({"deadline_at": "2000-01-01T00:00:00"}) < 0


@pytest.mark.asyncio
async def test_expired_deadline_stops_before_decision_or_tool_call():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.model = AsyncMock()
    state = {
        "deadline_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        "reason_loops": 0,
        "reason_loop_budget": 4,
    }

    result = await runtime.reason(state)
    guarded = await runtime.guard_tools(
        {
            "deadline_at": state["deadline_at"],
            "decision": {"tool_name": "search_logs"},
            "allowed_tools": ["search_logs"],
        }
    )

    assert result["stop_reason"] == "deadline"
    assert guarded["stop_reason"] == "deadline"
    assert guarded["pending_tool"] is None
    runtime.model.decide.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_call_is_cancelled_at_run_deadline():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.model = AsyncMock()
    runtime._prepare_context = AsyncMock(return_value={"evidence": []})

    async def slow_decision(_context):
        await asyncio.sleep(1)

    runtime.model.decide.side_effect = slow_decision
    state = {
        "deadline_at": (datetime.now(UTC) + timedelta(milliseconds=40)).isoformat(),
        "reason_loops": 0,
        "reason_loop_budget": 4,
        "scratchpad": [],
    }

    result = await runtime.reason(state)

    assert result["stop_reason"] == "deadline"
    assert result["decision"]["action"] == "final"
    runtime.model.decide.assert_awaited_once()


@pytest.mark.asyncio
async def test_final_chat_stream_falls_back_and_records_deadline_stop():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.model = AsyncMock()
    runtime._prepare_context = AsyncMock(return_value={"evidence": []})

    async def slow_answer(_context, on_token=None):
        await asyncio.sleep(1)

    runtime.model.stream_answer.side_effect = slow_answer
    state = {
        "mode": "chat",
        "decision": {"action": "final"},
        "deadline_at": (datetime.now(UTC) + timedelta(milliseconds=40)).isoformat(),
        "evidence": [{"summary": "日志查询超时，尚无请求级证据"}],
    }

    result = await runtime.finalize(state)

    assert result["stop_reason"] == "deadline"
    assert "日志查询超时" in result["final_response"]
    runtime.model.stream_answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_tool_observation_is_durable_and_completes_workspace_todo():
    incident_id = uuid4()
    evidence_id = uuid4()

    class SessionStub:
        def __init__(self):
            self.added = []

        def add(self, row):
            row.id = evidence_id
            self.added.append(row)

        async def flush(self):
            return None

        async def commit(self):
            return None

        async def rollback(self):
            return None

    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.session = SessionStub()
    runtime._incident_alive = AsyncMock(return_value=True)
    state = {
        "incident_id": str(incident_id),
        "intent": "investigate",
        "evidence": [],
        "scratchpad": [],
        "todos": [{"todo_id": "todo-1", "status": "running", "evidence_ids": []}],
        "pending_tool": {
            "name": "search_logs",
            "call_key": "search_logs:{}",
            "todo_id": "todo-1",
            "call_id": "run-1:todo-1",
        },
        "current_tool_result": {
            "ok": False,
            "summary": "日志服务超时",
            "error_code": "TIMEOUT",
            "data": {"coverage": "unknown"},
            "observed_at": "2026-12-02T10:00:00",
        },
        "workspace_revision": 2,
    }

    result = await runtime.record_observations(state)

    assert len(runtime.session.added) == 1
    persisted = runtime.session.added[0]
    assert persisted.data == {
        "ok": False,
        "error_code": "TIMEOUT",
        "coverage": None,
        "call_id": "run-1:todo-1",
        "tool_args": "{}",
        "truncated": False,
        "result": {"coverage": "unknown"},
    }
    assert result["evidence"][0]["evidence_id"] == str(evidence_id)
    assert result["scratchpad"][0]["status"] == "failed"
    assert result["scratchpad"][0]["evidence_ids"] == [str(evidence_id)]
    assert result["todos"][0]["status"] == "failed"
    assert result["todos"][0]["evidence_ids"] == [str(evidence_id)]
    assert result["pending_calls"] == []
    assert result["workspace_revision"] == 3
