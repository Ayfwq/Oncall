from types import SimpleNamespace
from uuid import uuid4

from oncall.agent.model_gateway import OpenAICompatibleProvider
from oncall.application.incident_memory import _successful_tool_sources


def test_review_parser_skips_trailing_prose_and_rejects_conflicting_objects():
    def valid(item):
        return isinstance(item.get("profile_changes"), list) and isinstance(
            item.get("procedures"), list
        )

    empty = '{"profile_changes": [], "procedures": []}'
    conflicting = '{"profile_changes": [{"key": "chat_language"}], "procedures": []}'
    parse = OpenAICompatibleProvider._structured_object
    assert parse(f"```json\n{empty}\n```\nOther details: {{}}", valid) == {
        "profile_changes": [],
        "procedures": [],
    }
    assert parse(f"{empty}\n{empty}", valid) is not None
    assert parse(f"{empty}\n{conflicting}", valid) is None


def test_only_successful_diagnostic_tool_results_can_support_sop_steps():
    successful = uuid4()
    legacy_successful = uuid4()
    failed = uuid4()
    rag = uuid4()
    rows = [
        SimpleNamespace(id=successful, source="search_logs", data={"ok": True}),
        # Before success/failure status was stored, only successful calls were
        # persisted. Keep those old evidence references usable.
        SimpleNamespace(id=legacy_successful, source="search_slow_sql_logs", data=None),
        SimpleNamespace(id=failed, source="search_logs", data={"ok": False}),
        SimpleNamespace(id=rag, source="search_knowledge", data={"ok": True}),
    ]

    sources = _successful_tool_sources(rows)

    assert sources == {
        successful: "search_logs",
        legacy_successful: "search_slow_sql_logs",
    }
