"""Dependency-free route contract test.

We intentionally inspect the router-module AST instead of importing the app here,
because the build sandbox does not contain asyncpg/LangGraph. Target-machine tests
exercise the live HTTP endpoints through scripts/e2e_smoke.py.
"""

from __future__ import annotations

import ast
from pathlib import Path

EXPECTED = {
    ("GET", "/api/projects/{pid}/incident-procedures"),
    ("POST", "/api/projects/{pid}/incident-procedures/{procedure_id}/{action}"),
    ("GET", "/api/health"),
    ("GET", "/api/servers"),
    ("POST", "/api/servers"),
    ("POST", "/api/servers/test"),
    ("PUT", "/api/servers/{sid}"),
    ("POST", "/api/servers/{sid}/test"),
    ("DELETE", "/api/servers/{sid}"),
    ("POST", "/api/webhooks/alertmanager"),
    ("GET", "/api/prometheus/projects/{pid}/database-metrics"),
    ("GET", "/api/prometheus/projects/{pid}/server-metrics/{component}"),
    ("GET", "/api/prometheus/projects/{pid}/application-metrics/{source_id}"),
    ("GET", "/api/conversations"),
    ("GET", "/api/memories"),
    ("POST", "/api/memories"),
    ("DELETE", "/api/memories/{memory_id}"),
    ("POST", "/api/conversations"),
    ("PATCH", "/api/conversations/{cid}"),
    ("DELETE", "/api/conversations/{cid}"),
    ("GET", "/api/conversations/{cid}/messages"),
    ("GET", "/api/conversations/{cid}/runs/{run_id}"),
    ("GET", "/api/conversations/{cid}/context-usage"),
    ("POST", "/api/conversations/{cid}/compact"),
    ("POST", "/api/conversations/{cid}/messages:stream"),
    ("GET", "/api/knowledge/citations/{chunk_id}"),
    ("GET", "/api/projects"),
    ("POST", "/api/projects"),
    ("POST", "/api/projects/onboard/python"),
    ("POST", "/api/projects/onboard/python/test"),
    ("PUT", "/api/projects/{pid}"),
    ("GET", "/api/projects/{pid}"),
    ("DELETE", "/api/projects/{pid}"),
    ("POST", "/api/projects/{pid}/test"),
    ("POST", "/api/projects/{pid}/metrics/discover"),
    ("POST", "/api/projects/{pid}/metrics/apply"),
    ("GET", "/api/projects/{pid}/snapshot"),
    ("GET", "/api/incidents"),
    ("DELETE", "/api/incidents"),
    ("GET", "/api/incidents/{iid}"),
    ("DELETE", "/api/incidents/{iid}"),
    ("POST", "/api/incidents/{iid}/investigate"),
    ("POST", "/api/incidents/{iid}/resolve"),
    ("POST", "/api/incidents/{iid}/conversation"),
    ("GET", "/api/incidents/{iid}/trace"),
    ("GET", "/api/monitoring/metrics"),
    ("GET", "/api/knowledge/documents"),
    ("POST", "/api/knowledge/documents"),
    ("GET", "/api/knowledge/jobs/{jid}"),
    ("POST", "/api/knowledge/documents/{did}/reindex"),
    ("DELETE", "/api/knowledge/documents/{did}"),
    ("POST", "/api/dev/incidents/trigger"),
    ("POST", "/api/dev/incidents/{iid}/recover"),
    ("GET", "/api/settings/readiness"),
    ("GET", "/api/settings/feishu"),
    ("PUT", "/api/settings/feishu"),
    ("DELETE", "/api/settings/feishu"),
    ("GET", "/api/settings/models"),
    ("PUT", "/api/settings/models"),
    ("POST", "/api/settings/models/discover"),
    ("POST", "/api/settings/models/test"),
    ("GET", "/api/model-profiles"),
    ("POST", "/api/model-profiles"),
    ("PUT", "/api/model-profiles/{profile_id}"),
    ("DELETE", "/api/model-profiles/{profile_id}"),
    ("POST", "/api/model-profiles/{profile_id}/activate"),
    ("GET", "/api/settings/tool-contracts"),
}


def test_fastapi_route_surface_matches_release_contract():
    router_dir = Path(__file__).parents[1] / "src/oncall/api/routers"
    actual = set()
    for path in router_dir.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                if not isinstance(dec.func.value, ast.Name) or dec.func.value.id != "router":
                    continue
                if dec.func.attr.lower() not in {"get", "post", "put", "patch", "delete"}:
                    continue
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    actual.add((dec.func.attr.upper(), dec.args[0].value))
    assert actual == EXPECTED
