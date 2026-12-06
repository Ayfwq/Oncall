# 项目配置与接入

## 创建服务器

目标服务器默认是 Linux + Docker。页面提供四组可复制命令：

1. Node Exporter：必装，整台服务器安装一次。
2. cAdvisor：必须，整台服务器安装一次。
3. Collector：必装，整台服务器安装一次，用于 Docker 日志、容器诊断和 PostgreSQL 只读诊断。
4. DCGM Exporter：只有 NVIDIA GPU 时安装。

填写对应地址与 Collector Token，通过“测试服务器”后保存。删除配置不会远程卸载采集器；已有项目引用时会拒绝删除。

服务器地址需要能从 Oncall API 访问。默认情况下，Prometheus 也需要能直接访问 Exporter。若 API 和 Prometheus 处于不同网络，可设置 `ONCALL_PROMETHEUS_PROXY_SERVER_SCRAPES=true`，并把 `ONCALL_PROMETHEUS_SCRAPE_BASE_URL` 设置为 Prometheus 能访问的 Oncall API 地址。同机 Windows API 与 Docker Desktop 的组合可填写 Exporter 的 Windows 回环地址，并用 `http://host.docker.internal:9900` 作为 Prometheus 访问 API 的地址。

使用 containerd 镜像存储的 Docker 环境，cAdvisor 可能需要挂载 Docker 引擎所在主机的 containerd socket。若 socket 位于 `/run/containerd/containerd.sock`，在 cAdvisor 的启动命令中加上 `-v /run/containerd:/run/containerd:ro`。项目预检会提示 cAdvisor 是否返回了对应 Compose 项目的容器资源样本。

## 创建项目

项目只填写：

- 项目名称与说明；
- 已绑定服务器；
- 应用 Prometheus `/metrics`；
- PostgreSQL 只读连接串；
- Docker Compose 项目名。

Compose 项目名用于把 cAdvisor 指标、Docker 日志和容器诊断限制在该项目，不会读取同机其他项目。一个服务器可以绑定多个项目，不需要重复安装采集器。

创建前验证服务器、应用指标、日志匹配和数据库连接。创建后默认停用，确认状态后开启；平台自动生成 Prometheus target 与统一规则。

Collector 必须能访问 PostgreSQL。如果连接串使用 Compose 服务名（如 `postgres`），把 Collector 接入该 Compose 网络。应用和数据库日志要能通过 `docker compose logs` 读取。慢 SQL 可通过 PostgreSQL 的 `log_min_duration_statement` 写入容器日志，再由 Oncall 查询。

只使用网页时设置 `ONCALL_FEISHU_ENABLED=false`。在网页新建会话时选择目标项目，使诊断工具使用该项目的采集配置。

## MCP 查询

平台 Agent 使用 MCP 查询项目指标、日志、容器和数据库信息。Collector 提供采集 API；MCP Server 在平台侧封装这些能力，目标服务器无须增加 MCP 安装项。

外部客户端绑定一个已有会话：项目工具使用该会话绑定的项目，事故上下文还需要绑定事件。当前告警查询覆盖该用户全部项目，知识库属于整个工作区。认证和配置见 [MCP.md](MCP.md)。

## 配置不变量

- Alertmanager Webhook 是唯一事件入口。
- 保存项目不会直接产生告警。
- 测试连接只做 dry-run，不创建 Incident。
- 数据库密码与 Collector Token 加密保存且不回显。
- 删除项目会同时从 Prometheus 目标和规则中移除。
