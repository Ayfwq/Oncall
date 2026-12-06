from __future__ import annotations

from typing import Any

CASUAL_MARKERS = ("你好", "您好", "嗨", "hello", "hi", "你是谁", "什么模型", "你是什么")
# A metric/resource word by itself does not imply a project-scoped query.
# For example, "CPU 持续过高怎么排查" is a general operations question and
# must be allowed to use the shared knowledge base without a project.
# Keep this list limited to explicit current-state/query language.
REALTIME_MARKERS = (
    "当前",
    "现在",
    "最近",
    "实时",
    "过去几分钟",
    "近几分钟",
    "过去一小时",
    "近一小时",
    "最新指标",
    "监控指标",
    "指标是多少",
    "指标怎么样",
    "查看指标",
    "查询指标",
    "查指标",
    "当前日志",
    "最近日志",
    "查看日志",
    "查询日志",
    "查日志",
    "有没有告警",
    "是否有告警",
    "告警状态",
    "当前状态",
    "健康状态",
    "health status",
)
OPS_MARKERS = (
    "docker",
    "linux",
    "postgres",
    "数据库",
    "备份",
    "部署",
    "安装",
    "故障",
    "异常",
    "日志",
    "log",
    "监控",
    "服务",
    "容器",
    "进程",
    "网络",
    "磁盘",
    "cpu",
    "内存",
    "api",
    "告警",
    "排查",
    "运维",
    "恢复",
)
INCIDENT_MARKERS = (
    "告警",
    "incident",
    "根因",
    "证据",
    "恢复了吗",
    "是否恢复",
    "这个问题",
    "影响",
    "为什么会这样",
    "当前状态",
)
METRICS_OVERVIEW_MARKERS = (
    "所有指标",
    "全部指标",
    "所有监控指标",
    "全部监控指标",
    "所有的监控指标",
    "全部的监控指标",
    "当前所有指标",
    "当前全部指标",
    "当前的所有指标",
    "当前的全部指标",
    "项目监控指标",
    "当前监控指标",
    "监控总览",
    "完整监控总览",
    "监控数据总览",
    "完整指标总览",
    "全量指标",
    "指标全不全",
    "指标覆盖",
    "监控覆盖",
    "监测哪些指标",
    "监控到哪些指标",
    "指标总览",
)


def classify_intent(
    message: str, *, project_id: str | None, incident_id: str | None, mode: str = "chat"
) -> dict[str, Any]:
    """Return an auditable first-pass route without calling tools or the LLM."""
    text = " ".join(str(message or "").strip().lower().split())
    if incident_id and mode == "investigate":
        return _route(
            "incident_investigation", True, True, True, bool(project_id), True, "监控事件触发调查"
        )
    # A list of outstanding alerts spans the user's projects. The shared ops
    # conversation has no project_id, but the database query is user-scoped.
    if any(marker in text for marker in ("告警", "异常", "incident")) and any(
        marker in text for marker in ("哪些", "列表", "还有", "有没有", "多少", "未恢复", "未解决")
    ):
        return _route("active_alerts", True, False, False, False, True, "查询用户项目的未恢复告警")
    if not incident_id and any(
        marker in text
        for marker in ("这个告警", "这条告警", "刚才的告警", "上面那个告警", "该告警")
    ):
        route = _route("clarification", True, False, True, False, False, "多告警主会话需要明确事件")
        route["clarification_question"] = "请在对应的告警卡片点击“追问此告警”，或提供事件 ID。"
        return route
    if (
        incident_id
        and mode in ("follow_up", "chat")
        and (
            not any(marker in text for marker in OPS_MARKERS)
            or any(marker in text for marker in INCIDENT_MARKERS)
        )
    ):
        return _route(
            "incident_followup", True, True, True, bool(project_id), True, "当前会话关联 Incident"
        )
    if any(marker in text for marker in CASUAL_MARKERS) and not any(
        marker in text for marker in OPS_MARKERS
    ):
        return _route("casual_chat", False, False, False, False, False, "问候或身份类问题")
    is_ops = any(marker in text for marker in OPS_MARKERS)
    realtime = any(marker in text for marker in REALTIME_MARKERS)
    if any(marker in text for marker in METRICS_OVERVIEW_MARKERS):
        if not project_id:
            return _route(
                "clarification", True, False, False, True, True, "实时指标查询需要明确项目"
            )
        return _route(
            "project_metrics_overview",
            True,
            False,
            False,
            True,
            True,
            "汇总已绑定项目的实时指标并检查容器状态",
        )
    if realtime:
        if not project_id:
            return _route("clarification", is_ops, False, False, True, True, "实时查询需要明确项目")
        if (
            is_ops
            and not incident_id
            and any(marker in text for marker in ("查", "多少"))
            and any(marker in text for marker in ("连接数", "连接使用率"))
            and not any(marker in text for marker in ("排查", "历史", "趋势", "为什么", "原因", "怎么"))
        ):
            return _route(
                "database_connections", True, False, False, True, True, "查询当前项目数据库连接"
            )
        return _route(
            "project_query", True, True, False, True, True, "问题包含项目实时状态或诊断信号"
        )
    if is_ops:
        return _route("ops_qa", True, True, False, False, False, "运维问题需要知识库增强")
    return _route("casual_chat", False, False, False, False, False, "未识别为运维问题")


def _route(
    intent: str,
    is_ops: bool,
    knowledge: bool,
    incident: bool,
    project: bool,
    realtime: bool,
    reason: str,
) -> dict[str, Any]:
    return {
        "intent": intent,
        "route_confidence": 0.9 if intent not in ("casual_chat", "clarification") else 0.8,
        "route_reason": reason,
        "is_ops_related": is_ops,
        "requires_knowledge": knowledge,
        "requires_project": project,
        "requires_incident": incident,
        "requires_realtime": realtime,
        "clarification_question": "请先选择或绑定要查询的监控项目。"
        if intent == "clarification"
        else None,
    }
