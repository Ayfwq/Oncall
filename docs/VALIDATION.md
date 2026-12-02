# 验证记录

最后验证：2026-12-02，本地开发环境。

## 本次结果

通过 `scripts/validate-local.ps1` 验证：

| 检查 | 结果 |
| --- | --- |
| Python 编译 | 通过 |
| Python 离线测试 | 138 项通过 |
| PostgreSQL 集成测试 | 11 项通过 |
| Milvus / RAG 集成测试 | 10 项通过 |
| 前端测试 | 7 项通过 |
| Ruff | 通过 |
| Mypy 全量类型检查 | 通过：97 个 Python 源文件，0 条错误（包含未标注函数体）；已加入 `validate-local.ps1` 门禁 |
| 前端生产构建 | 通过；入口 JS 约 117 KB（gzip 45 KB），聊天页约 173 KB（gzip 73 KB），其余页面按路由拆分加载 |
| 依赖锁 | `uv lock --check` 通过 |
| PostgreSQL / Milvus / 本地 Prometheus / Alertmanager | 检查时均可连接或健康 |

Python 共 159 项通过，前端 7 项通过。`oncall-doctor` 检查时显示 DeepSeek、Embedding、Rerank 配置存在；本次完整本地验证没有重新发起外部模型 API 检查。

验证脚本会检查外部命令的退出码。任一测试、Lint、类型检查或构建失败时，脚本以失败结束，不会继续打印 `LOCAL VALIDATION: PASS`。

## API 路由分层

`backend/src/oncall/api/main.py` 只负责创建 FastAPI 应用、生命周期、中间件和挂载路由。业务接口按职责放在 `api/routers/`：`system`、`servers`、`conversations`、`projects`、`incidents`、`knowledge`、`settings`。跨路由共用的 UUID 解析、Collector 健康检查和敏感运行配置脱敏放在 `api/shared.py`。新增接口时放入对应 Router，并由 `main.py` 挂载；路由契约测试扫描 Router 文件并检查 URL/方法没有意外变化。

## 尚未完成的验收

- **真实业务项目的端到端诊断：** 目前没有恢复一套可用的业务项目抓取与日志/慢 SQL 目标。现有 Prometheus、Collector、SQL 关联测试使用隔离测试容器或回放数据，不能证明已在用户的真实 Python 服务上定位过故障。
- **真实告警 UI 全链路：** API 和 PostgreSQL 集成覆盖告警窗口、追问、结案等路径，但还没有浏览器端从 Alertmanager 告警进入窗口、用户完成结案、复盘任务写入、下一次告警召回程序记忆的端到端验收。
- **本地 HTTP E2E：** 已验证脚本在飞书开启时会于创建测试项目之前停止；完整冒烟未运行，因为当前 API 绑定了飞书聊天，继续运行可能外发测试告警。
- **SOP 自动学习的结果诊断：** PostgreSQL/Milvus 的版本发布、切换、撤回已用真实服务验证；一个真实 LLM 复盘样例没有产出已接受的 SOP。当前还不能从结构化追踪判断它是模型没有抽取、候选校验拒绝，还是比较器合理地选择不写入。
- **最大上下文窗口：** 270K 阈值的应用侧滑窗/摘要边界有回放测试，但尚未向 DeepSeek 发送接近 270K 的真实请求，也未确认供应商对 300K 窗口和工具协议的实际限制。
- **评估独立性：** 当前 30 题合成回放和 LLM 裁判可运行；候选与裁判使用同一模型，结果不能替代人工审阅或独立模型复核。LangSmith 的线上实验上传也尚未配置凭据。

以上限制与本次通过的本地测试不同：本地服务集成通过不等于真实业务环境验收通过。

## 验证命令

| 入口 | 用途 |
| --- | --- |
| `scripts/test.ps1 -Layer offline` | 无外部服务的 Python 测试 |
| `scripts/test.ps1 -Layer integration` | PostgreSQL/API/Milvus 相关集成测试，缺服务时报错 |
| `scripts/test.ps1 -Layer rag` | RAG/Milvus 集成测试，缺服务时报错 |
| `scripts/validate-local.ps1` | 本地依赖检查、编译、分层测试、Ruff、Mypy、前端测试和生产构建 |
| `scripts/e2e-local.ps1` | 本地 HTTP 端到端冒烟；需要应用运行。飞书通知已启用时默认拒绝运行；只有绑定测试聊天后才传 `-AllowFeishuNotifications` |
| `scripts/evaluate-incident.ps1` | Incident 评估回放；具体模型和数据边界见评估说明 |
| `scripts/evaluate-rag.ps1` | 可选 Ragas 质量评估 |
