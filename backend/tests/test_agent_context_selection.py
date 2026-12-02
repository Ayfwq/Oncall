from oncall.agent.graph import OncallGraphRuntime, _select_workspace_items


def test_workspace_selection_keeps_failed_and_recent_notes_and_selects_relevant_history():
    state = {
        "user_message": "订单接口为什么变慢？",
        "goal": "调查订单接口延迟",
        "focus": ["/orders"],
        "scratchpad": [
            {"note_id": "old-db", "summary": "数据库连接池正常", "status": "observed"},
            {"note_id": "relevant-sql", "summary": "订单 SQL 执行时间升高", "status": "observed"},
            {"note_id": "failed", "summary": "日志查询超时", "status": "failed"},
            {"note_id": "latest-a", "summary": "最近检查 A", "status": "observed"},
            {"note_id": "latest-b", "summary": "最近检查 B", "status": "observed"},
            {"note_id": "latest-c", "summary": "最近检查 C", "status": "observed"},
        ],
        "evidence": [
            {
                "evidence_id": "unrelated",
                "summary": "磁盘空间正常",
                "source_tool": "query_runtime_resources",
            },
            {
                "evidence_id": "sql",
                "summary": "订单 SQL 执行时间升高",
                "source_tool": "search_slow_sql_logs",
            },
            {"evidence_id": "last", "summary": "最后一次观测", "source_tool": "search_logs"},
        ],
    }

    selected = _select_workspace_items(state)

    note_ids = {item["note_id"] for item in selected["selected_scratchpad"]}
    assert {"failed", "latest-a", "latest-b", "latest-c", "relevant-sql"} <= note_ids
    assert "old-db" not in note_ids
    evidence_ids = {item["evidence_id"] for item in selected["selected_evidence"]}
    assert evidence_ids == {"sql", "last"}
    assert len(selected["selected_scratchpad"]) <= 12
    assert len(selected["selected_evidence"]) <= 10


def test_context_assembly_uses_selected_workspace_views_without_mutating_raw_state():
    runtime = OncallGraphRuntime.__new__(OncallGraphRuntime)
    runtime.tool_specs = []
    raw_notes = [{"note_id": "old", "summary": "原始旧笔记"}]
    state = {
        "user_message": "现在的问题",
        "scratchpad": raw_notes,
        "selected_scratchpad": [{"note_id": "selected", "summary": "本轮相关笔记"}],
        "evidence": [{"evidence_id": "raw", "summary": "原始证据"}],
        "selected_evidence": [{"evidence_id": "selected-evidence", "summary": "本轮证据"}],
    }

    context = runtime._context(state, fit=False)

    assert context["scratchpad"][0]["note_id"] == "selected"
    assert context["evidence"][0]["evidence_id"] == "selected-evidence"
    assert state["scratchpad"] == raw_notes
    assert state["evidence"][0]["evidence_id"] == "raw"
