import pytest
from oncall.collector.app import DatabaseRequest, RuntimeQuery, _slow_sql_logging_enabled, app
from pydantic import ValidationError


def test_collector_exposes_all_read_only_diagnostic_routes():
    paths = set(app.openapi()["paths"])
    assert {
        "/health",
        "/v1/docker/discover",
        "/v1/logs/search",
        "/v1/database/diagnose",
        "/v1/runtime/diagnose",
    } <= paths


def test_collector_rejects_unknown_diagnostic_checks():
    with pytest.raises(ValidationError):
        DatabaseRequest(dsn="postgresql://example", checks=["drop_database"])
    with pytest.raises(ValidationError):
        RuntimeQuery(checks=["kill_process"])


def test_collector_distinguishes_slow_query_logs_from_pg_stat_statements():
    assert _slow_sql_logging_enabled("500ms")
    assert _slow_sql_logging_enabled("0")
    assert not _slow_sql_logging_enabled("-1")
    assert not _slow_sql_logging_enabled("off")
