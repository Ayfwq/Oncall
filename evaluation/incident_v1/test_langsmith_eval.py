from types import SimpleNamespace

from langsmith_eval import make_evaluator, make_target


def test_target_returns_an_explicit_error_record_for_a_missing_export():
    output = make_target({})( {"case_id": "INC-01"} )
    assert output["id"] == "INC-01"
    assert output["target_error"] == "run export is missing this case"


def test_evaluator_returns_status_total_and_each_dimension_without_network_calls():
    scored = {
        "status": "scored",
        "passed": True,
        "total": 87.5,
        "scores": {"grounding": 4, "investigation": 3},
        "hard_failures": [],
        "verdict": {"reasons": {"grounding": "有请求级证据", "investigation": "检查有效"}},
    }
    evaluator = make_evaluator(
        {"INC-01": {"fixture": 1}},
        {"INC-01": {"gold": 1}},
        {"dimensions": {}},
        scorer=lambda *_args: scored,
    )
    run = SimpleNamespace(outputs={"id": "INC-01", "trace": [], "report": "报告"})
    example = SimpleNamespace(inputs={"case_id": "INC-01"})

    result = evaluator(run, example)

    assert set(result) == {"results"}
    feedback = {item.key: item for item in result["results"]}
    assert feedback["evaluation_status"].value == "scored"
    assert feedback["incident_pass"].score is True
    assert feedback["incident_total"].score == 87.5
    assert feedback["grounding"].score == 1.0
    assert feedback["grounding"].comment == "有请求级证据"
