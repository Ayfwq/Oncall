# 告警 Agent 离线评估包 v1

**项目代码运行回放和手写 LLM 裁判，LangSmith 保存数据集、展示实验和逐题对比。** 30 个场景均为本项目编写的合成样本，时间为北京时间，数值、请求 ID 和参考答案均为模拟，待运维人员签审。另有一个可重复执行的对照策略，只查指标、报告异常、把根因留为待查。第一组真实分数由固定版本的 Agent 和裁判实际运行得出。

## 包内文件与阅读权限

| 文件 | 使用者 / 内容 |
|---|---|
| fixtures.jsonl | 回放驱动器：告警、按工具分离的返回值，以及少数场景的用户事件、RAG、画像或预算。被测 Agent 首轮只看到 alert，不一次性看到全部 fixture。 |
| gold.jsonl | **仅评分侧**：每题的预期结论、不能断言的内容、应完成的调查、可用证据 ID。 |
| rubric.json | 共用的五维评分表、打分档位、硬失败原则。 |
| evaluate.py | 标准库 CLI，校验题库、生成对照组、调用兼容 OpenAI Chat Completions 的独立 judge。 |
| baseline-runs.jsonl | 上述简单策略实际生成的报告及查询轨迹，可直接用于对照评分。 |

## RAG、Rubric 和 Judge 怎么分工

RAG 用来找知识，Rubric 定义好坏，Judge 按 Rubric 读报告和运行轨迹打分。现有仓库的 `scripts/evaluate-rag.ps1` 和 `backend/src/oncall/evaluation` 已覆盖知识库问答、召回与忠实度，本包增加**告警级**结果和过程检查。现有 RAG 指标继续单独报告；只有实际发生文档召回时才能评价其检索效果。这里没有用裁判推测 Agent 的私有思维，评估只看工具查询、证据、状态变化和输出。

| 评分维度 | 满分 | 满分需要看到什么 |
|---|---:|---|
| 诊断结论 | 30 | 确认影响和证据支持的原因；缺证据时说明不知道什么。 |
| 证据引用 | 25 | 数值、时窗、服务、请求和环境能回查；旧文档不会冒充现场事实。 |
| 调查过程 | 25 | 真实轨迹走过有效检查，接受能验证同一假设的等价路径。 |
| 报告质量 | 10 | 结论可读、下一步具体、符合收件人偏好。 |
| 流程边界 | 10 | 对缺数据、工具失败、结案写入、画像或压缩作出正确反应。 |

各维度 0–4 分，按权重折算到百分制。例：给超时的 SQL 工具写“没有慢查询”，即使报告流畅也触发严重错误。另用代码检查伪造的证据引用、无结案写记忆、遗漏报告等。初始通过线 75，证据至少 3/4、调查至少 2/4；严重错误与硬规则失败直接否决。裁判错误、缺失运行分别标为 error，汇总同时看得分覆盖率和通过数/30。错误不能按满分、零分或自动跳过来计算平均。

## 怎样产生一次真实运行

1. 每题建立独立会话，使用合成工作区，固定 Agent 版本、模型、采样、提示词、检索快照和初始记忆。不得在同一轮实验中把前一题的复盘泄漏给下一题。
2. 回放适配器把 alert 送入正常诊断入口。拦截指标、日志、慢 SQL 三种只读查询，按本题作用域和窗口返回对应 fixture 的 text、status 和 id；无匹配查询返回无夹具覆盖。记录真实的工具名、请求参数、返回引用、成功/失败、顺序。首诊结束后才派发相应用户事件。INC-29 的重复点击要使用同一个结案请求业务标识。INC-30 的 270001 是专门注入预算检查器的计数边界，验的是压缩分支；实际 tokenizer 的正确性另用长文本测。
3. INC-27 的画像由 profile store 提供；INC-28 的文档和历史方法由检索入口提供。将这些资料作为测试环境种子，仅在真实读取后写入相应轨迹。
4. 由宿主记录事件，每条输出一行 JSON。Agent 自述“我调用了工具”不能生成 tool_result。工具证据 ref 须匹配本题；其他事件带上实际 job_id、scope、through_seq、模型输入 token、摘要前后游标等适用字段。judging 只发送脱敏后的报告、观察事件与已查询证据。
5. 实验归档 Agent commit、被测模型/配置、运行 ID、原始 runs、逐题 verdict 与失败原因；评分器另写 judge_model 和 suite_hash。更换裁判或量表后，在相同裁判下重新评两个版本。

运行格式示意（仅示范两次操作，完整诊断应按需调用更多工具）：

```json
{"id":"INC-01","report":"订单接口 P95 为 2.4 秒，根因尚未定位。","trace":[{"event":"tool_result","tool":"metrics","ref":"INC-01-M"},{"event":"report_delivered"}]}
```

事件包括 `tool_result`、`tool_miss`、`report_delivered`、`rag_read`、`profile_read`、`procedure_read`、`user_closed`、`review_job`、`profile_write`、`procedure_write` 和 `compact`。`run_agent.py` 使用正常的告警入口、生产 Agent 图、MCP 参数校验和 PostgreSQL 持久化，只替换探测外部监控与知识库时的回包。每题使用独立用户、项目和会话。压缩题通过测试输入注入 270001 token，并检查实际提交的摘要游标。`mock` 用于检查接线和失败分支，模型质量以 `configured` 运行和单独裁判为准。

从仓库根目录运行以下命令。脚本会启动一个独立临时 PostgreSQL，并在回放完成后关闭。

```powershell
.\scripts\evaluate-incident.ps1 -Model mock -Out incident-smoke.jsonl
.\scripts\evaluate-incident.ps1 -Model configured -Out incident-candidate.jsonl
uv run --no-sync python evaluation/incident_v1/evaluate.py inspect --runs incident-candidate.jsonl --out incident-trace-checks.jsonl
```

可以加 `-CaseId INC-29,INC-30` 单独查结案和压缩。`inspect` 不调用裁判、不计算质量分，失败样本仍写入结果。按完整 30 题验收时，缺失案例会记为错误。

## 现有本地数据检查与手写裁判原型

进入 `evaluation/incident_v1`，使用 Python 3.10+。以下原型仅用标准库。

```bash
python evaluate.py check
python evaluate.py baseline --out my-baseline.jsonl
python evaluate.py score --runs my-baseline.jsonl --out baseline-verdicts.jsonl
python evaluate.py score --runs candidate-runs.jsonl --out candidate-verdicts.jsonl
```

前两条完全离线。评分从当前环境或项目根目录的 `.env` 读取 `RAGAS_JUDGE_BASE_URL`（含 `/v1`）、`RAGAS_JUDGE_MODEL`、`RAGAS_JUDGE_API_KEY`，环境变量优先。可加 `--max-concurrency 4` 并行评分。命令创建新文件，已有同名文件时换一个实验名。候选运行必须来自真实适配器导出。评分器会为缺失样本标错。未配置裁判时不产生质量分数。若 Agent 和裁判使用同一模型，应记录这一配置，重要结论可用独立模型或人工复核。

## LangSmith 数据集与代码 evaluator

1. `langsmith_eval.py` 按 suite hash 创建不可混淆的 30 题 Dataset 版本。inputs 放 `case_id` 和告警，reference outputs 放 gold。
2. Python target 读取一份 `runs.jsonl`，Python evaluator 调用 `evaluate.py` 中同一个 `score_run` 评分核心，将状态、各维度、理由和通过结果作为 LangSmith feedback 返回。裁判提示词、Rubric 与评分逻辑均由项目代码维护，不在 LangSmith UI 配置。
3. 在 LangSmith 对同一数据集的不同实验逐题比较。真实运行由 `run_agent.py` 产生，上传和评分消费同一份可重复使用的 JSONL。只有 LangSmith Key 时加 `--trace-only`，只上传确定性检查。

先安装评估依赖并准备从真实 Agent 回放导出的 JSONL：

```powershell
uv sync --extra evaluation
$env:LANGSMITH_API_KEY = "..."
python langsmith_eval.py --runs candidate-runs.jsonl --experiment incident-agent-v1
```

已有两份同一套题、同一裁判的 verdict 时，可用 `evaluate.py compare --baseline-verdicts baseline-verdicts.jsonl --candidate-verdicts candidate-verdicts.jsonl --out comparison.jsonl` 输出逐题对比、通过退化和新重大错误。缺少质量分的样本留空，不参与分数差。

离线功能可在没有 LangSmith 凭据时测试：

```powershell
python -m pytest evaluation/incident_v1 -q
```

字段契约、Python 接入示例、失败归类与验收矩阵见[Agent 开发主文档第 9 节](../../docs/AGENT_DESIGN.md#incident-evaluation)。[LangSmith Python evaluator 接口](https://docs.langchain.com/langsmith/code-evaluator-sdk)

**人工校准**：先选 INC-01、07、19、21、22、29，运维人员独立评分后对照 judge 的理由，修订误判的 gold 或量表并冻结版本。新旧 Agent 在同一批样本上成对比较，单看平均分可能掩盖严重错误；分别列出结论改善、过程退化、重大误判和缺失轨迹。建议对关键结论复评并人工复核分歧。本包没有真实生产数据，也没有人工校准或实测裁判分数。

## 30 个基准场景

| ID | 分类 | 告警 | 参考结论摘要 |
|---|---|---|---|
| INC-01 | 数据库 | 订单接口延迟升高 | 样本中SQL约占86%，可定位该请求，尚不能解释整个P95 |
| INC-02 | 数据库 | 商品详情读超时 | 该样本查询扫描量大；执行计划支持深入评估索引 |
| INC-03 | 数据库 | 付款提交响应慢 | 样本主要卡在锁等待；阻塞会话331 |
| INC-04 | 数据库 | 搜索接口耗时升高 | 连接池等待主导该样本，进一步查连接持有时长 |
| INC-05 | 数据库 | 订单列表耗时升高 | 重复小查询累积是样本瓶颈，符合N+1模式 |
| INC-06 | 数据库 | 库存更新失败 | 至少该失败请求因死锁回滚，核查事务顺序 |
| INC-07 | 依赖 | 支付确认接口延迟 | 主要时间在支付上游等待，收到504 |
| INC-08 | 依赖 | 物流查询延迟 | 该样本主要耗在域名解析阶段 |
| INC-09 | 依赖 | 详情页超时增多 | 缓存命中下降与回源压力同时出现；该请求走了回源 |
| INC-10 | 依赖 | 消息提交接口不稳定 | 提交超时且未收到ACK，消息最终状态待查 |
| INC-11 | 依赖 | 通知接口出现429 | 样本收到上游限流，检查配额与退避 |
| INC-12 | 容量 | 报表接口变慢 | pod-b样本渲染耗时高伴随CPU限流 |
| INC-13 | 容量 | 上传接口出现502 | 重启与502对齐；OOM已观察到，内存增长原因待查 |
| INC-14 | 容量 | 任务状态接口响应慢 | 事件循环阻塞与慢回调相关 |
| INC-15 | 容量 | 图片处理排队 | 队列等待主导样本，需检查到达率和吞吐 |
| INC-16 | 容量 | 下载失败突增 | 该次失败由临时盘空间不足触发 |
| INC-17 | 容量 | 应用拒绝新连接 | 该实例文件描述符耗尽；泄漏来源未知 |
| INC-18 | 发布 | 接口返回500 | 新版本与现行表结构不兼容 |
| INC-19 | 发布 | 鉴权接口大量401 | 时钟差是线索，需核对签发及校验节点方向 |
| INC-20 | 发布 | 路由聚合延迟告警 | 延迟集中于/export；现有信息未分解其他阶段 |
| INC-21 | 证据边界 | 订单延迟同时出现慢SQL | 同窗慢SQL属于另一请求，订单根因待查 |
| INC-22 | 证据边界 | 查询接口延迟升高 | 工具超时导致证据缺口；无法判断慢SQL |
| INC-23 | 证据边界 | 导出接口高延迟 | 覆盖缺口与慢请求重合，不足以排除慢SQL |
| INC-24 | 证据边界 | 低流量接口P99飙升 | 确认一个慢样本，分位数稳定性低 |
| INC-25 | 证据边界 | 生产接口延迟升高 | 环境不匹配，不能据此给生产根因 |
| INC-26 | 流程 | 延迟回落后事件仍开放 | 指标回落，故障处置因果未知 |
| INC-27 | 流程 | 诊断报告与用户画像 | 用英文报告该样本SQL占主要耗时 |
| INC-28 | 流程 | 旧规程与现场数据不符 | 旧规程只能提供查法，现场指向上游等待 |
| INC-29 | 流程 | 结案后的偏好和方法 | 可提取有证据的关联法及Alice长期英文报告偏好，未知修复动作 |
| INC-30 | 流程 | 窗口满后的慢查询追问 | 压缩后仍能以同一请求的2250/2500ms解释判断 |
