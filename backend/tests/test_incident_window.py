from types import SimpleNamespace

from oncall.agent.graph import OncallGraphRuntime
from oncall.application.memory_policy import split_incident_turns


def test_window_retains_two_completed_turns_and_current_question():
    def message(role, text):
        return SimpleNamespace(role=role, content=text, metadata_json={})

    messages = [
        message("user", "old question"),
        message("assistant", "old answer"),
        message("user", "second question"),
        message("assistant", "second answer"),
        message("user", "third question"),
        message("assistant", "third answer"),
        message("user", "current question"),
    ]
    old, kept = split_incident_turns(messages, budget=1)
    assert [m.content for m in old] == ["old question", "old answer"]
    assert [m.content for m in kept] == [m.content for m in messages[2:]]


def test_context_evidence_uses_recent_items_and_keeps_retrieval_references():
    items = [
        {
            "evidence_id": f"e-{index}",
            "summary": f"observation {index}",
            "source_ref": f"tool-run-{index}",
            "data": {"rows": ["x" * 10000]},
        }
        for index in range(15)
    ]

    view = OncallGraphRuntime._compact_evidence(items)

    assert [item["evidence_id"] for item in view] == [f"e-{i}" for i in range(5, 15)]
    assert view[-1]["source_ref"] == "tool-run-14"
    assert view[-1]["data"]["truncated"] is True
    assert "preview" in view[-1]["data"]
