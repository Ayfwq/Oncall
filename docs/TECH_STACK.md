# 技术栈与代码目录

版本以 `pyproject.toml` / `uv.lock` 和 `frontend/package.json` / `package-lock.json` 为准。

| 层 | 技术 | 用途 |
| --- | --- | --- |
| 后端 | Python 3.13、FastAPI、Uvicorn、Pydantic | HTTP API、配置与数据校验 |
| Agent | LangGraph、MCP Python SDK、HTTPX | 调查编排、工具调用、模型接口 |
| 数据 | PostgreSQL、SQLAlchemy、Alembic | 业务数据、审计、持久化与迁移 |
| 知识库 | Docling、Milvus | 文档分块、Dense/BM25 检索与 RRF；远程 Embedding/Rerank |
| 监控 | Prometheus、Alertmanager | 指标历史、规则、告警聚合 |
| 服务器采集 | Node Exporter、cAdvisor、Collector、可选 DCGM Exporter | 主机、容器、日志、数据库与 GPU 信息 |
| 前端 | Vue 3、TypeScript、Vite、Element Plus、Vue Router | 管理页面与流式会话 |
| 通道 | lark-oapi | 飞书 WebSocket 与消息发送 |
| 部署 | Docker Compose、Nginx、systemd | 服务运行、反向代理、Git 拉取更新 |
| 开发验证 | pytest、Ruff、Vitest；可选 Ragas | 回归、代码检查、前端测试与 RAG 评估 |

PyTorch / torchvision 为 Docling 的锁定依赖；评估依赖放在 `evaluation` extra，不随生产服务安装。

| 目录 | 职责 |
| --- | --- |
| `backend/src/oncall/api` | FastAPI 应用、依赖和 HTTP 路由，负责输入输出与认证边界 |
| `backend/src/oncall/application` | 项目、会话、事件、配置等应用用例 |
| `backend/src/oncall/domain` | 领域枚举、DTO 和查询窗口等基础规则 |
| `backend/src/oncall/infrastructure` | 数据库模型、会话和外部持久化基础设施 |
| `backend/src/oncall/agent` | Agent 调查图、上下文、路由和模型调用 |
| `backend/src/oncall/tools` | 9 个诊断工具的定义、调用范围、执行审计和 MCP 接入，详见 [MCP 工具接入](MCP.md#工具) |
| `backend/src/oncall/integrations` | Prometheus、服务器采集器等外部系统适配 |
| `backend/src/oncall/monitoring` | 指标目录、告警信号与项目配置探测 |
| `backend/src/oncall/collector` | 安装在目标服务器上的采集 API |
| `backend/src/oncall/rag` | 文档摄取、Embedding、索引和知识检索 |
| `backend/src/oncall/evaluation` | RAG/Agent 评测命令、数据收集和报告生成代码 |
| `backend/src/oncall/cli` | Oncall 自检命令，例如 `oncall-doctor` |
| `backend/src/oncall/workers`、`jobs` | 后台工作进程和持久任务队列 |
| `backend/src/oncall/channels` | 飞书消息通道和通知策略 |
| `backend/src/oncall/bootstrap`、`security`、`tokenizers` | 配置与日志启动、安全工具、随包分发的 tokenizer 资源 |
| `backend/alembic`、`backend/tests` | 数据库迁移和后端测试 |
| `frontend/src` | Vue 页面、组件、API 客户端和前端测试 |
| `scripts`、`deploy` | 本地开发维护脚本和生产部署配置 |
| 顶层 `evaluation`、`examples` | 评测数据集、案例和项目配置示例；评测执行代码在 `backend/src/oncall/evaluation` |

`.env`、`data`、`logs` 和 `output` 是本地配置、运行数据、日志或生成产物，不属于源码。`.deploy_tmp` 是被 Git/Docker 排除的本地部署暂存目录；确认部署归档不再需要后再清理。`frontend/dist` 和 `.vite` 属于前端构建/缓存产物。

本地开发安装 `uv sync --locked --extra dev` 和 `npm --prefix frontend ci`；RAG 评估另加 `evaluation` extra。维护入口统一为 `start-all.ps1`、`test.ps1`、`validate-local.ps1`、`e2e-local.ps1`、`evaluate-rag.ps1` 和 `setup-feishu.ps1`，均位于 `scripts`。
