# 诊断工具目录

此目录集中放置 Oncall 可调用的诊断工具、参数定义和 MCP 接口。

| 文件 | 职责 |
| --- | --- |
| `definitions.py` | 工具名称、说明、参数结构和参数校验。 |
| `context.py` | 工具调用的项目、告警事件、运行记录和处置步骤上下文。 |
| `service.py` | 项目范围校验、超时控制、执行审计，以及 9 个工具的分发和主要查询逻辑。 |
| `server.py` | 通过 MCP Python SDK 发布工具定义并接收调用。 |
| `client.py` | Agent 在进程内调用诊断工具。 |
| `http.py` | 外部 MCP HTTP 入口、身份校验和请求处理。 |

## 工具代码入口

| 工具 | 入口 |
| --- | --- |
| `query_active_alerts` | `service.py` → `_active_alerts` |
| `query_incident_context` | `service.py` → `_incident_context` |
| `query_current_metrics` | `service.py` → `_current_metrics` |
| `query_metric_history` | `service.py` → `_metric_history` |
| `search_logs` | `service.py` → `_dispatch` → `oncall/integrations/observability.py` → `search_logs` |
| `search_slow_sql_logs` | `service.py` → `_dispatch` → `oncall/integrations/observability.py` → `search_slow_sql_logs` |
| `query_database_health` | `service.py` → `_dispatch` → `oncall/integrations/observability.py` → `query_database` |
| `query_runtime_resources` | `service.py` → `_dispatch` → `oncall/integrations/observability.py` → `query_runtime_resources` |
| `search_knowledge` | `service.py` → `_dispatch` → `oncall/rag/retrieval.py` → `search` |

修改工具名称、说明或参数时查看 `definitions.py`；修改权限范围、审计或调用分发时查看
`service.py`。Prometheus、日志、数据库和知识库的数据读取仍放在各自的集成层，供工具和
后台采集流程共同使用。
