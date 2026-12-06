from oncall.agent.graph import _metrics_overview_answer


def _row(value: float, **labels):
    return {"metric": labels, "value": [1_798_000_000, str(value)]}


def test_metrics_overview_lists_available_groups_and_marks_missing_samples():
    metrics = {
        "host.cpu.percent": [_row(12.5)],
        "host.memory.percent": [_row(55)],
        "app.up": [_row(1)],
        "app.http.rps": [],
        "container.status.last_seen": [
            _row(1, name="/demo-api-1", container_label_com_docker_compose_service="api")
        ],
        "container.cpu.percent": [
            _row(3.2, name="/demo-api-1", container_label_com_docker_compose_service="api")
        ],
        "container.memory.usage_percent": [
            _row(28, name="/demo-api-1", container_label_com_docker_compose_service="api")
        ],
        "container.memory.working_set_bytes": [
            _row(8 * 1024**2, name="/demo-api-1", container_label_com_docker_compose_service="api")
        ],
        "container.memory.limit_bytes": [
            _row(32 * 1024**2, name="/demo-api-1", container_label_com_docker_compose_service="api")
        ],
        "db.up": [_row(1)],
        "db.connections.active": [_row(6)],
        "db.connections.max": [_row(100)],
        "db.connections.utilization_percent": [_row(6)],
        "db.lock_waits": [_row(0)],
        "db.long_transactions": [_row(1)],
        "db.deadlocks_total": [_row(0)],
        "db.cache_hit_percent": [_row(99.6)],
        "db.replication_lag_seconds": [_row(0)],
    }
    answer = _metrics_overview_answer(
        {"metrics": metrics, "diagnostic_only": ["log.error_count", "db.slow_queries"]},
        {"containers": []},
    )

    assert "CPU 12.5%" in answer
    assert "请求速率 未采到" in answer
    assert "P95 未采到" in answer
    assert "api: 未知" in answer
    assert "CPU 3.2%" in answer
    assert "内存 28.0%" in answer
    assert answer.count("内存 28.0%") == 1
    assert "连接 6/100" in answer
    assert "缓存命中率 99.6%" in answer
    assert "慢 SQL" in answer
    assert "不会误报为 0" in answer
