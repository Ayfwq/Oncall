import io
import json

import evaluate
import pytest
from evaluate import ROOT, baseline, compare_verdicts, inspect_export, inspect_run, load


def test_first_report_uses_only_evidence_available_at_delivery():
    case = load(ROOT / "fixtures.jsonl")["INC-21"]
    run = baseline(case)
    args = run["trace"][0]["args"]
    run["trace"].append({
        "event": "tool_result",
        "tool": "slow_sql",
        "ref": case["tools"]["slow_sql"]["id"],
        "args": args,
        "status": "ok",
    })

    evidence, failures = inspect_run(case, run)

    assert set(evidence) == {case["tools"]["metrics"]["id"]}
    assert failures == []


def test_valid_fixture_id_cannot_substitute_for_matching_scope():
    case = load(ROOT / "fixtures.jsonl")["INC-21"]
    run = baseline(case)
    run["trace"][0]["args"]["environment"] = "staging"

    evidence, failures = inspect_run(case, run)

    assert evidence == {}
    assert failures == ["tool evidence outside fixture scope"]


def test_offline_inspection_requires_a_committed_summary_at_the_boundary():
    case = load(ROOT / "fixtures.jsonl")["INC-30"]
    run = baseline(case)
    run["followups"] = ["关于本次追问，这是结案前保留的证据。"]
    run["trace"].append({"event": "compact", "input_tokens": 270001, "through_seq": None})
    _, failed = inspect_export(case, run)
    assert failed["hard_failures"]
    run["trace"][-1]["through_seq"] = 4
    _, inspected = inspect_export(case, run)
    assert inspected["status"] == "inspected"
    assert inspected["hard_failures"] == []
    assert inspected["total"] is None


def test_compare_does_not_turn_an_error_into_zero_score():
    judged = {"status": "scored", "passed": True, "total": 80, "suite_hash": "suite", "judge_model": "judge"}
    broken = {**judged, "status": "judge_error", "passed": False, "total": None}
    (row,) = compare_verdicts({"x": judged}, {"x": broken}, ["x"])
    assert row["score_delta"] is None
    assert row["baseline_passed"] and not row["candidate_passed"]
    with pytest.raises(ValueError, match="same suite"):
        compare_verdicts({"x": judged}, {"x": {**broken, "suite_hash": "other"}}, ["x"])


def test_judge_retries_once_when_required_reasons_are_missing(monkeypatch):
    for key, value in {
        "RAGAS_JUDGE_BASE_URL": "https://example.invalid/v1",
        "RAGAS_JUDGE_MODEL": "fixture-model",
        "RAGAS_JUDGE_API_KEY": "fixture-key",
    }.items():
        monkeypatch.setenv(key, value)
    verdict = {"scores": {"grounding": 3}, "reasons": {"grounding": "Evidence M1"},
               "critical": False, "critical_reason": ""}
    responses = iter([{k: v for k, v in verdict.items() if k != "reasons"}, verdict])
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(json.loads(request.data))
        body = {"choices": [{"message": {"content": json.dumps(next(responses))}}]}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(evaluate, "urlopen", fake_urlopen)
    assert evaluate.judge({}, {"dimensions": {"grounding": {}}}) == verdict
    assert len(requests) == 2 and "不要省略 reasons" in requests[-1]["messages"][0]["content"]
