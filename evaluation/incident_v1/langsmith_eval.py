"""Run exported incident-agent traces through the hand-written judge in LangSmith.

This command evaluates an existing JSONL export. It deliberately does not
pretend that fixture replays are live Agent executions: the export must be
produced by the project's replay adapter or by the baseline command.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from evaluate import ROOT, inspect_export, load, score_run, suite_hash
from langsmith import Client, evaluate
from langsmith.evaluation import EvaluationResult, EvaluationResults


def get_or_create_dataset(client: Client, fixtures: dict, gold: dict, digest: str):
    dataset_name = f"pulseops-incident-v1-{digest[:12]}"
    if client.has_dataset(dataset_name=dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_name)
    else:
        dataset = client.create_dataset(
            dataset_name,
            description="Versioned synthetic PulseOps incident diagnosis benchmark.",
            metadata={"suite_hash": digest, "suite": "incident_v1"},
        )

    existing = list(client.list_examples(dataset_id=dataset.id, limit=1000))
    by_case: dict[str, list] = {}
    for example in existing:
        case_id = (example.inputs or {}).get("case_id")
        by_case.setdefault(str(case_id), []).append(example)
    if any(len(items) > 1 for items in by_case.values()):
        raise ValueError(f"LangSmith dataset {dataset_name} contains duplicate case IDs")
    if set(by_case) - set(fixtures):
        raise ValueError(f"LangSmith dataset {dataset_name} contains unknown case IDs")

    for case_id, case in fixtures.items():
        if case_id in by_case:
            example = by_case[case_id][0]
            if example.inputs != {"case_id": case_id, "alert": case["alert"]}:
                raise ValueError(f"LangSmith example {case_id} differs from the frozen fixture")
            if example.outputs != {"gold": gold[case_id]}:
                raise ValueError(f"LangSmith reference {case_id} differs from the frozen gold")
            continue
        client.create_example(
            dataset_id=dataset.id,
            inputs={"case_id": case_id, "alert": case["alert"]},
            outputs={"gold": gold[case_id]},
            metadata={"suite_hash": digest, "case_id": case_id},
        )
    return dataset


def make_target(runs: dict):
    def target(inputs: dict) -> dict:
        case_id = str(inputs["case_id"])
        run = runs.get(case_id)
        if run is None:
            return {
                "id": case_id,
                "trace": [],
                "report": "",
                "target_error": "run export is missing this case",
            }
        return run

    return target


def make_evaluator(fixtures: dict, gold: dict, rubric: dict, scorer=score_run):
    def incident_judge(run, example):
        case_id = str(example.inputs["case_id"])
        result = scorer(fixtures[case_id], gold[case_id], run.outputs or {}, rubric)
        feedback = [
            EvaluationResult(
                key="evaluation_status",
                value=result["status"],
                comment=result.get("error"),
            ),
        ]
        if result["status"] == "inspected":
            feedback.append(EvaluationResult(
                key="trace_valid", score=not result["hard_failures"],
                comment=" | ".join(result["hard_failures"]) or None,
            ))
        else:
            feedback.append(EvaluationResult(
                key="incident_pass", score=bool(result["passed"]),
                comment=" | ".join(result.get("hard_failures", [])) or None,
            ))
        if result.get("total") is not None:
            feedback.append(EvaluationResult(key="incident_total", score=result["total"]))
            for name, score in (result.get("scores") or {}).items():
                reason = (result.get("verdict", {}).get("reasons") or {}).get(name)
                feedback.append(EvaluationResult(key=name, score=score / 4, comment=reason))
        for index, failure in enumerate(result.get("hard_failures", []), 1):
            feedback.append(
                EvaluationResult(key=f"hard_failure_{index}", score=0, comment=failure)
            )
        return EvaluationResults(results=feedback)

    return incident_judge


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", required=True, type=Path, help="Agent or baseline JSONL export")
    parser.add_argument("--experiment", required=True, help="Human-readable experiment prefix")
    parser.add_argument("--max-concurrency", type=int, default=1)
    parser.add_argument("--trace-only", action="store_true", help="Upload deterministic checks without a judge model")
    args = parser.parse_args()
    if args.max_concurrency < 1:
        parser.error("--max-concurrency must be at least 1")

    fixtures, gold = (load(ROOT / name) for name in ("fixtures.jsonl", "gold.jsonl"))
    rubric = json.loads((ROOT / "rubric.json").read_text(encoding="utf-8"))
    if set(fixtures) != set(gold) or len(fixtures) != 30:
        raise ValueError("the frozen suite must contain 30 aligned fixtures and gold rows")
    runs = load(args.runs)
    if set(runs) - set(fixtures):
        raise ValueError("run export contains unknown case IDs")
    digest = suite_hash()

    client = Client()
    dataset = get_or_create_dataset(client, fixtures, gold, digest)

    def deterministic(case, _gold, run, _rubric):
        return inspect_export(case, run)[1]

    results = evaluate(
        make_target(runs),
        data=dataset.id,
        evaluators=[make_evaluator(fixtures, gold, rubric, scorer=deterministic if args.trace_only else score_run)],
        client=client,
        experiment_prefix=args.experiment,
        description=f"suite={digest}; run_export={args.runs.name}",
        metadata={"suite_hash": digest, "run_export": args.runs.name, "trace_only": args.trace_only},
        max_concurrency=args.max_concurrency,
        error_handling="log",
    )
    print(
        json.dumps(
            {"dataset": dataset.name, "experiment": results.experiment_name, "suite_hash": digest},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
