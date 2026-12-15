# HugeGraph MCP

[English](README.md)

HugeGraph MCP 是 HugeGraph Server 的安全、可控 Model Context Protocol 适配层。它提供稳定的结构化工具，统一执行配置和权限检查，并持久化不可变写入计划与执行结果。

**要求 HugeGraph Server >= 1.7.0。** 默认图路径是 `DEFAULT/hugegraph`，依赖旧版本不具备的 graphspace 路由 API。

## 快速开始

安装已发布版本不需要克隆仓库。以下命令面向当前仓库准备的发行版本，正式发布到 PyPI 后才可使用。
发布前请使用[开发者说明](#开发者说明)中的源码方式验证。
本次发行使用 `core`／`legacy`；上一版 `1.7.1` 使用 `v2_core`／`v1`。
发布步骤见[发布流程](docs/releasing.md)。

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，然后以只读模式启动：

```bash
export HUGEGRAPH_URL=http://hugegraph.example.com:8080
export HUGEGRAPH_GRAPH_PATH=DEFAULT/hugegraph
export HUGEGRAPH_USER=admin
export HUGEGRAPH_PASSWORD=admin
export HUGEGRAPH_MCP_READONLY=true

uvx hugegraph-mcp@1.8.0
```

默认传输模式（`HUGEGRAPH_MCP_TRANSPORT=stdio`）下，进程通过 stdout 提供 MCP JSON-RPC（也可配置为 `streamable-http`、`http` 或 `sse`）。除非明确需要受控写入，请保持 `HUGEGRAPH_MCP_READONLY=true`。不设置 `HUGEGRAPH_MCP_TOOLSET` 即使用默认 `core` 工具集。需要 10 工具的兼容工具集时使用 `legacy`；从 `1.7.1` 升级请参考下文的工具集命名与迁移说明。

支持 JSON Server 配置的 MCP 客户端可使用：

```json
{
  "mcpServers": {
    "hugegraph": {
      "command": "uvx",
      "args": ["hugegraph-mcp@1.8.0"],
      "env": {
        "HUGEGRAPH_URL": "http://hugegraph.example.com:8080",
        "HUGEGRAPH_GRAPH_PATH": "DEFAULT/hugegraph",
        "HUGEGRAPH_USER": "admin",
        "HUGEGRAPH_PASSWORD": "admin",
        "HUGEGRAPH_MCP_READONLY": "true"
      }
    }
  }
}
```

## 开发者说明

源码试用可在仓库根目录运行同一 checkout 的两个包：

```bash
uvx --no-config --no-cache --with ./hugegraph-python-client --from ./hugegraph-mcp hugegraph-mcp
```

从 PR checkout 的仓库根目录执行。安装 uv 后，创建独立环境并安装同分支的 MCP 与客户端：

```bash
uv venv --python 3.12 .venv-mcp
uv --no-config pip install --python .venv-mcp -e ./hugegraph-python-client -e ./hugegraph-mcp
```

使用上方环境变量配置实际的 HugeGraph 地址和凭据，然后启动（macOS/Linux）：

```bash
.venv-mcp/bin/python -m hugegraph_mcp.server
```

Windows PowerShell：

```powershell
.\.venv-mcp\Scripts\python.exe -m hugegraph_mcp.server
```

此安装使用当前 checkout 的两个包，不依赖作者机器上的路径或已有虚拟环境。`--no-config` 避免把根目录的 LLM 依赖约束应用于独立 MCP 环境。

在 MCP 客户端配置中，将 `command` 设为自己 checkout 下此 Python 解释器的绝对路径，`args` 设为 `["-m", "hugegraph_mcp.server"]`。

连接后先调用 `inspect_graph_tool(include_raw_schema=true)`，确认 `hugegraph_server_status="available"`，再对已有标签执行有界结构化查询（将 `person` 替换为实际标签）：

```json
{"name":"query_graph_data_tool","arguments":{"target":"vertex","operation":"page","label":"person","limit":5}}
```

[架构与规划](docs/architecture.md) · [完整集成检查](docs/integration.md) · [发布顺序](docs/releasing.md)

使用 MCP Inspector 可以验证连接，并调用 `inspect_graph_tool(include_counts=true)` 查看图状态：

![MCP Inspector 查看图状态](https://raw.githubusercontent.com/hugegraph/hugegraph-ai/fb6a3d91c26fc82cc4e0a98667e9d49418659bcf/docs/images/mcp/inspector.png)

结构化查询的 `limit` 默认为 `100`（合法范围 `1–500`，若 `HUGEGRAPH_MCP_MAX_RESULT_ITEMS` 更小则以其为上限）。超过上限的 ID 批次或超出条数/字节限制的返回结果会被直接拒绝而不截断。

## 对外工具面

在默认 `HUGEGRAPH_MCP_CORE_PROFILE=compat` 下，`core` 工具集注册 24 个工具（`mcp_tool_contract_version="2.0"`），`legacy` 注册 10 个工具。将 `HUGEGRAPH_MCP_CORE_PROFILE` 设为 `lean` 时启用按能力过滤的 `3.0` 契约（提供 `prepare_write_tool`、`validate_schema_tool`，并在开启 AI 时提供 `retrieve_context_tool`，同时隐藏未开启的写/管理/AI/占位工具）。工具已注册不代表其所有操作都已启用。

| 工具 | 工具集 | 说明 |
|------|------|------|
| `inspect_graph_tool` | legacy、core | 查看连接、schema 摘要、只读状态和工具契约 |
| `generate_gremlin_tool` | legacy、core | 生成 Gremlin；在硬资源预算合同验证前禁止执行 |
| `execute_gremlin_read_tool` | legacy、core | 为兼容保留注册；公开 Raw Gremlin 执行当前返回 `FEATURE_DISABLED` |
| `extract_graph_data_tool` | legacy、core | 抽取候选图数据，不写图 |
| `design_schema_tool` | legacy、core | 提供 schema 设计建议 |
| `apply_schema_tool` | legacy、core | 校验或预览单个 schema 创建/追加；core 支持确认执行 |
| `import_graph_data_tool` | legacy、core | 校验并预览结构化点边创建；确认当前返回 `FEATURE_DISABLED` |
| `delete_graph_data_tool` | legacy、core | 预览精确删除；支持确认删除边 |
| `refresh_vid_embeddings_tool` | legacy、core | 管理写工具，仅在 admin mode 与写入均启用时开放 |
| `execute_gremlin_write_tool` | legacy、core | 为兼容保留注册；公开 Raw Gremlin 执行当前返回 `FEATURE_DISABLED` |
| `inspect_schema_tool` | core | 查看并筛选 schema 对象及关系 |
| `query_graph_data_tool` | core | 执行类型化、有界的点边读取 |
| `traverse_graph_tool` | core | 执行有界图遍历（`neighbors`、`k_out`、`shortest_path`、`paths`） |
| `search_vid_embeddings_tool` | core | 通过 HugeGraph-AI 进行 VID 语义相似度检索（需启用 `HUGEGRAPH_MCP_ALLOW_AI=true`） |
| `get_task_status_tool` | core | 管理读工具，查询单个 HugeGraph 异步任务状态（不含原始大结果） |
| `list_tasks_tool` | core | 管理读工具，分页列出 HugeGraph 异步任务 |
| `cancel_task_tool` | core | 管理写工具，按 `task_id` 请求取消 HugeGraph 异步任务 |
| `list_graphs_tool` | core | 管理读工具，列出当前 graphspace 下的可用图 |
| `mutate_graph_properties_tool` | core | 预览属性变更；缺少原子 CAS 时禁止确认 |
| `confirm_write_tool` | core | 仅通过 `plan_id` 确认一个持久化计划 |
| `get_write_status_tool` | core | 仅通过 `plan_id` 查询计划及操作的持久化结果 |
| `list_write_plans_tool` | core | 按最近时间顺序列出当前操作者拥有的写计划 |
| `cancel_write_plan_tool` | core | 将未执行的 `ISSUED` 写计划取消并转为 `EXPIRED` |
| `reconcile_write_tool` | core | 仅通过 `plan_id` 和只读检查协调 `UNKNOWN` 或 `PARTIAL` 结果 |
| `prepare_write_tool` | lean (`3.0`) | 统一写前干跑规划入口，覆盖 `schema`、`import`、`properties`、`delete` |
| `validate_schema_tool` | lean (`3.0`) | 校验内联 JSON 或 `artifact_id`。安装 `hugegraph-llm-sdk` 时返回 `validation_scope="schema_structure"`。独立安装时检查必要集合和引用，返回 `validation_scope="limited_fallback"`。 |
| `retrieve_context_tool` | lean (`3.0`) | 通过 HugeGraph-AI `/v1/retrieve-context` 执行图/向量/混合证据检索（需 `HUGEGRAPH_MCP_ALLOW_AI=true`） |

空白或未知的 `HUGEGRAPH_MCP_TOOLSET` 值会导致启动报错；未设置时使用 `core`。工具注册在进程启动时确定，修改工具集后需要重启服务。

## MCP Resources 与 Prompts

服务端注册了 6 个 MCP Resource 模板（`hugegraph://` 图资源支持订阅与失效通知；`plan://` 订阅会被显式拒绝）和 6 个 MCP Prompts：

### Resources

| URI 模板 | 名称 | 说明 |
|----------|------|------|
| `hugegraph://{deployment}/{graphspace}/{graph}/schema` | `hugegraph_schema` | 带 SHA-256 指纹的有界 HugeGraph Schema JSON 快照 |
| `hugegraph://{deployment}/{graphspace}/{graph}/summary` | `hugegraph_summary` | 图身份信息、标签摘要及观测到的实体数量 |
| `hugegraph://{deployment}/{graphspace}/{graph}/embeddings/vid` | `hugegraph_vid_embeddings` | 目标图的 AI VID 向量索引状态 |
| `plan://{plan_id}` | `hugegraph_write_plan` | 脱敏后的写计划与持久化回执只读视图（按操作者归属校验） |
| `artifact://{artifact_id}` | `hugegraph_artifact_manifest` | 不可变抽取/预览 Artifact 的清单视图（按操作者与租户校验） |
| `artifact://{artifact_id}/parts/{part_id}` | `hugegraph_artifact_part` | 不可变 MCP Artifact 的有界分片读取视图 |

> 资源变更通知当前使用 MCP `resources/subscribe`（`2025-11-25` 协议）；MCP `2026-07-28` 的 `subscriptions/listen` 与持久化 Streamable HTTP `event_store` 断流重放暂未启用（PostgreSQL 多实例仍通过 Outbox Relay 实时失效本地缓存）。

### Prompts

| Prompt | 参数 | 说明 |
|--------|------|------|
| `explore_graph` | `question`, `depth=2` | 引导使用 schema 与 summary 资源进行有界只读图探索 |
| `design_graph_schema` | `use_case`, `constraints?` | 引导带冲突检查的渐进式 HugeGraph Schema 设计 |
| `review_write_plan` | `plan_id` | 审查待执行写计划（不触发确认执行） |
| `investigate_write_status` | `plan_id` | 引导排查 `PARTIAL`/`UNKNOWN` 写计划的回执与对账 |
| `ingest_text_to_graph` | `text_source`, `graph_goal?` | 引导文本抽取、Schema 对齐及 dry-run 预览导入（不自动确认） |
| `optimize_gremlin_query` | `query`, `symptom?` | 引导基于 Schema 的 Gremlin 查询限界与优化 |

## 统一响应格式

高层工具返回：

```json
{
  "ok": true,
  "data": {},
  "error": null,
  "warnings": [],
  "next_actions": [],
  "meta": {
    "request_id": "req-...",
    "graph": "hugegraph",
    "graphspace": "DEFAULT",
    "readonly": true,
    "duration_ms": 12.3
  }
}
```

失败响应设置 `ok=false`。调用方必须遵守稳定的 `error.type` 和 `error.retryable`。

## 工具集命名与迁移

`core` 和 `legacy` 选择同一个包内的工具分组，不是包发行版本、HugeGraph Server
版本或 MCP 协议版本。默认 `compat` 配置下，`core` 与 `legacy` 都返回
`mcp_tool_contract_version="2.0"`；选择 `HUGEGRAPH_MCP_CORE_PROFILE=lean` 时返回
`mcp_tool_contract_version="3.0"`。

从 `1.7.1` 升级时：

- 将 `HUGEGRAPH_MCP_TOOLSET=v2_core` 改成 `core`，将 `v1` 改成 `legacy`。
  旧值仍作为已弃用的输入别名接受，启动时记录迁移警告，不维护独立实现。
- `inspect_graph_tool` 的 `data.toolset` 和 `meta.toolset` 只返回 `core` 或
  `legacy`，即使输入的是旧别名。比较这些字段的客户端需要更新；不新增第二个同义字段。
- 不设置变量即使用默认值。空白或未知值（包括 `v2`）现在会阻止启动，不再自动回落到兼容工具集。
- 修改配置后需要重启。工具注册、行为分支和状态报告使用同一个启动时选择结果。

兼容性新增功能加入 `core`，不会因为增加工具而创建新的编号工具集。`legacy` 保留
兼容接口并接受必要修复。破坏性工具变更或未来移除别名，需要明确迁移说明并遵循项目
发行兼容流程；本次不设定别名移除时间。两种工具集都不会绕过 readonly、AI、admin
或后端能力检查。

## 写入安全合同

规范写入流程仅使用服务端签发的 `plan_id`：

```text
结构化 dry-run
  -> 审查具体目标、警告和变更摘要
  -> 获取持久化不可变 plan_id
  -> confirm_write_tool(plan_id)
  -> get_write_status_tool(plan_id)
  -> 必要时 reconcile_write_tool(plan_id)
```

确认调用不接收原始 payload，持久化计划是唯一执行依据。每个操作都有持久化回执；再次提交已经完成的 `plan_id` 时返回已记录结果，不会再次写入。

`APPLIED` 表示全部操作均已证明写入成功。`PARTIAL` 表示至少一个操作已写入，但整个 workflow 未完全成功。`UNKNOWN` 表示服务无法证明某个操作是否已经提交；调用方必须查询状态并执行 reconcile，禁止盲目重复写入。

旧的 `plan_hash`、`nonce`、`expires_at` locator 只在 plan-ID 合同引入后的首个兼容版本中保留于 legacy 写入入口。这三个字段必须同时提供，不得与 `plan_id` 混用，并会返回 `LEGACY_CONFIRMATION_DEPRECATED` 警告；兼容确认与 `plan_id` 共享同一份 `PlanStore` 账本并通过 `WriteExecutor` 执行（任一协议取消或消费均同步生效）。新集成必须调用 `confirm_write_tool(plan_id)`。

内置 SQLite plan store（`HUGEGRAPH_MCP_PLAN_STORE=sqlite`）只适用于单个可写 MCP 实例，当 `HUGEGRAPH_MCP_WRITE_INSTANCE_COUNT` 大于一时会 fail closed。多实例部署请安装可选 PostgreSQL 依赖（`hugegraph-mcp[postgres]`），配置 `HUGEGRAPH_MCP_PLAN_STORE=postgres` 及 `HUGEGRAPH_MCP_PLAN_STORE_DSN`，并在所有实例间为 `HUGEGRAPH_MCP_STATE_DIR` 挂载共享读写卷，以确保 `LocalArtifactStore`（`artifact://`）的清单与分片可跨实例读取。

### 操作边界

- 可确认的 schema plan 只能包含一个 `create_property_key`、`create_vertex_label`、`create_edge_label`、`append_vertex_label` 或 `append_edge_label`。成功状态为 `APPLIED`。索引创建、`eliminate` 和 `drop` 不在 apply 范围内。
- 图导入始终仅支持预览，因为 HugeGraph 1.7.0 的原子 create-if-absent 能力尚未得到验证。预览返回 `confirmable=false`、`preview_only=true`，不签发 `plan_id`；确认返回 `FEATURE_DISABLED` 且不写入。
- 属性变更仅支持预览。HugeGraph 1.7.0 没有原子 compare-and-set 属性更新，确认请求返回 `FEATURE_DISABLED`。
- 孤立点删除仅支持预览。Docker 并发测试已证明 HugeGraph 1.7.0 无法原子保证“仅在没有关联边时删除”；确认请求返回 `FEATURE_DISABLED`。请显式删除关联边，再通过独立受控维护路径处理顶点。
- 精确边删除可确认，因为计划绑定了具体 edge ID。

Schema 和图数据 dry-run 在操作数超过 200 或 payload 超过 1 MiB 时会拒绝返回可用预览或计划。

### Raw Gremlin 边界

所有公开 Raw Gremlin 执行路径均被禁用，包括 `execute_gremlin_read_tool`、`execute_gremlin_write_tool` 和 `generate_gremlin_tool(execute=true)`。admin mode 不能绕过此限制。只有部署环境证明服务端 evaluation/wait timeout、服务端结果条数上限、客户端流式字节上限以及只读 principal 全部可用后，才可开放 Raw Gremlin 执行。响应完整落入内存后的条数或字节检查只是输出保护，不构成硬资源预算。

结构化读取仍可使用。`generate_gremlin_tool(execute=false)` 还需要 `HUGEGRAPH_MCP_ALLOW_AI=true` 和已配置的 AI 服务。

## 配置

| 环境变量 | 默认值 | 说明 |
|----------|--------|------|
| `HUGEGRAPH_URL` | `http://127.0.0.1:8080` | HugeGraph Server URL |
| `HUGEGRAPH_GRAPH_PATH` | `DEFAULT/hugegraph` | `GRAPH_SPACE/GRAPH_NAME` |
| `HUGEGRAPH_GRAPHSPACE`、`HUGEGRAPH_GRAPH` | 未设置 | 显式值会覆盖 `HUGEGRAPH_GRAPH_PATH` |
| `HUGEGRAPH_USER` | `admin` | HugeGraph 用户名 |
| `HUGEGRAPH_PASSWORD` | 空 | HugeGraph 密码 |
| `HUGEGRAPH_MCP_TOOLSET` | `core` | `core` 或 `legacy`；空白或未知值导致启动失败 |
| `HUGEGRAPH_MCP_CORE_PROFILE` | `compat` | `compat`（`2.0`，24 个工具）或 `lean`（`3.0`，按能力过滤并启用 `prepare_write_tool`/`validate_schema_tool`/`retrieve_context_tool`） |
| `HUGEGRAPH_MCP_CONFIRMATION_MODE` | `manual` | `manual` 或 `elicitation`（仅 stdio：要求交互式 MCP elicitation 确认后方可执行 `confirm_write_tool`，审批记录保存于进程内存，并禁用旧版直接确认与直连管理员写入路径） |
| `HUGEGRAPH_MCP_READONLY` | `true` | 为 true 时禁止全部受控写入 |
| `HUGEGRAPH_MCP_ALLOW_AI` | `false` | 是否允许调用 HugeGraph-AI |
| `HUGEGRAPH_MCP_ADMIN_MODE` | `false` | 是否启用符合条件的管理/调试工具 |
| `HUGEGRAPH_AI_URL` | `http://127.0.0.1:8001` | HugeGraph-AI URL |
| `HUGEGRAPH_AI_TOKEN` | 未设置 | 可选的 HugeGraph-AI bearer token |
| `HUGEGRAPH_AI_GRAPH_URL` | 未设置 | 已弃用且不生效；请在 AI 服务侧配置 `GRAPH_URL` |
| `HUGEGRAPH_CONNECT_TIMEOUT_SECONDS` | `0.5` | HugeGraph 连接超时；范围 `0.001..86400` |
| `HUGEGRAPH_READ_TIMEOUT_SECONDS` | `15` | 结构化 HugeGraph 读取超时；范围 `0.001..86400` |
| `HUGEGRAPH_WRITE_TIMEOUT_SECONDS` | `15` | HugeGraph 数据与 schema 写入超时；范围 `0.001..86400` |
| `HUGEGRAPH_AI_TIMEOUT_SECONDS` | `30` | HugeGraph-AI HTTP 超时；范围 `1..86400` |
| `HUGEGRAPH_MCP_TIMEOUT_SECONDS` | `30` | AI 超时的废弃兼容配置 |
| `HUGEGRAPH_MCP_MAX_RESULT_ITEMS` | `100` | 响应完整落入内存后的条数保护；范围 `1..1000000` |
| `HUGEGRAPH_MCP_MAX_RESULT_BYTES` | `1048576` | 响应完整落入内存后的字节保护；范围 `1..1073741824` |
| `HUGEGRAPH_MCP_MAX_REPEAT_TIMES` | `10` | 查询深度超过该值时给出 Gremlin 成本警告。只对能识别的写法做尽力检查：只读查询里第一个 `times(N)`，`N` 须为整数字面量且 `times` 后紧跟 `(`，也不核对它属于哪个 `repeat()`。后面的 `times(n)` 和 `times (100)` 这类写法不检查。警告不拦截查询 |
| `HUGEGRAPH_MCP_PLAN_STORE` | `sqlite` | 持久化 plan store 后端（`sqlite` 或 `postgres`） |
| `HUGEGRAPH_MCP_PLAN_STORE_DSN` | 未设置 | PostgreSQL 连接 DSN（当 `HUGEGRAPH_MCP_PLAN_STORE=postgres` 时必填） |
| `HUGEGRAPH_MCP_WRITE_INSTANCE_COUNT` | `1` | 可写 MCP 实例数；SQLite 要求精确为一 |
| `HUGEGRAPH_MCP_STATE_DIR` | `$XDG_STATE_HOME/hugegraph-mcp` 或 `~/.local/state/hugegraph-mcp` | SQLite plan store（`write_plans.sqlite3`）、可选的只读升级前遗留迁移源（`confirmations.sqlite3`，单机本地）与 `LocalArtifactStore`（`artifacts/`）目录；PostgreSQL 多实例部署需为 `artifacts/` 挂载共享读写卷 |
| `HUGEGRAPH_MCP_TRANSPORT` | `stdio` | MCP 传输方式（`stdio`、`http`、`streamable-http` 或 `sse`） |
| `HUGEGRAPH_MCP_HTTP_HOST` | `127.0.0.1` | HTTP/SSE 传输监听地址 |
| `HUGEGRAPH_MCP_HTTP_PORT` | `8000` | HTTP/SSE 传输监听端口；范围 `1..65535` |
| `HUGEGRAPH_MCP_HTTP_PATH` | `/mcp` | HTTP 传输字面量端点路径（禁止与 `/healthz`、`/readyz`、SSE `FASTMCP_MESSAGE_PATH` 重合，且不允许路由模板参数） |
| `HUGEGRAPH_MCP_REQUIRE_AUTH` | `true` | HTTP/SSE 传输是否强制要求 Bearer 认证（设为 `0`/`false`/`no`/`off` 关闭；`/healthz` 与 `/readyz` 保持免认证） |
| `HUGEGRAPH_MCP_BEARER_SECRET` | 未设置 | 可选的 HTTP/SSE 静态共享密钥 Bearer Token（去除空白后非空时生效，且优先于 OAuth2/JWKS） |
| `HUGEGRAPH_MCP_BEARER_SCOPES` | `mcp:read`（只读）或 `mcp:read,mcp:write`（可写） | 使用 `HUGEGRAPH_MCP_BEARER_SECRET` 认证时授予的逗号分隔权限作用域列表（显式设为空白时 fail-closed 为无作用域；HTTP 管理员工具需额外包含 `mcp:admin`） |
| `HUGEGRAPH_MCP_DEPLOYMENT` | `default` | MCP Resource URI 中的部署标识 |
| `HUGEGRAPH_MCP_EVENT_BUS` | `memory` | 用于资源失效通知的进程内事件总线后端 |
| `HUGEGRAPH_MCP_GRAPH_ROUTES` | 未设置 | JSON 路由定义。配置后必须显式包含 `default` 路由供公开工具/资源/提示词使用（不会静默合成无限制的 `default` 路由）；全局只读与服务端策略同时生效。工具参数不支持切换其他别名。 |
| `HUGEGRAPH_MCP_ALLOWED_TENANTS` | 未设置 | 可选的逗号分隔服务端租户白名单，对已认证的非 stdio 请求生效（HTTP 中间件返回 403，工具/资源/提示词返回 `AUTHORIZATION_FAILED`），不依赖 `HUGEGRAPH_MCP_GRAPH_ROUTES` |
| `HUGEGRAPH_MCP_OAUTH_ISSUER` | 未设置 | Bearer 校验期望的 OAuth2/OIDC `iss` 声明 |
| `HUGEGRAPH_MCP_OAUTH_AUDIENCE` | 未设置 | Bearer 校验期望的 OAuth2/OIDC `aud` 声明（配置 OAuth/JWKS 时必填以保持 fail-closed） |
| `HUGEGRAPH_MCP_OAUTH_JWKS_URL` | 未设置 | RS256/ES256 Bearer Token 校验的远程 JWKS URL |
| `HUGEGRAPH_MCP_OAUTH_JWKS_JSON` | 未设置 | 内联 JWKS JSON 字符串（配置后优先于远程拉取） |
| `HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES` | 未设置 | 可选的逗号分隔必需作用域列表，用于 OAuth JWT 校验以及已认证的非 stdio 工具/资源/提示词访问控制，不依赖 `HUGEGRAPH_MCP_GRAPH_ROUTES` |

布尔值不区分大小写，支持 `1/true/yes/on` 和 `0/false/no/off`。非法值采用安全默认值；非法、非有限或越界的数值采用文档默认值。

推荐默认配置为 `HUGEGRAPH_MCP_READONLY=true`、`HUGEGRAPH_MCP_ALLOW_AI=false`、`HUGEGRAPH_MCP_ADMIN_MODE=false`。

### AI 服务配置

启用 AI 相关工具（`search_vid_embeddings_tool`、`refresh_vid_embeddings_tool`、`extract_graph_data_tool`、`generate_gremlin_tool`，以及 `lean` 配置下的 `retrieve_context_tool`；`design_schema_tool` 仅读取实时 schema，不调用 HugeGraph-AI）需完成以下配置：

1. 在 MCP 侧设置 `HUGEGRAPH_MCP_ALLOW_AI=true`、`HUGEGRAPH_AI_URL`，以及 `HUGEGRAPH_AI_TOKEN`（若 AI 服务开启认证）。
2. 在 HugeGraph-AI 服务侧配置与 MCP 一致的 `GRAPH_URL`、`GRAPH_NAME` 与 `GRAPH_SPACE`（未设置或空白 `GRAPH_SPACE` 视为 `DEFAULT`；`HUGEGRAPH_AI_GRAPH_URL` 已失效）。
3. 使用 `refresh_vid_embeddings_tool`（调用 `POST /v1/vid-embeddings/refresh`）时，需在 MCP 开启 `HUGEGRAPH_MCP_READONLY=false`、`HUGEGRAPH_MCP_ADMIN_MODE=true` 并传入 `confirm=true`；同时在 AI 服务侧开启 `ENABLE_LOGIN=true`、`HUGEGRAPH_LLM_ENABLE_THIN_WRITES=true`，并配置与 `HUGEGRAPH_AI_TOKEN` 一致的 `USER_TOKEN`。
4. **VID 索引升级说明**：所有 GraphSpace（含 `DEFAULT`）均将本地与远程 VID 索引（`graph_vids_pt_<target_hash>`）绑定至物理图目标（归一化 `graph_url`、`graphspace`、`graph`）。本地 FAISS 索引强校验 `vid_index_meta.json` 归属元数据（`graph`、`graphspace`、归一化 `graph_url`、`backend`、`index_generation >= 1`）；远程向量库（Milvus / Qdrant）通过 `graph_vids_pt_<target_hash>` 跨副本隔离物理目标而不强制要求本地 sidecar（因此无本地 `vid_index_meta.json` 的新副本仍可读取已有远程集合，返回 `coverage_status="ready"`、`index_generation=0`；若本地 sidecar 存在且损坏或不匹配仍 fail-closed 为 `coverage_status="missing"`）。升级前无命名空间的旧 `graph_vids` 或未绑定物理目标的 `graph_vids_ns` 索引默认 fail-closed（返回 `coverage_status="missing"`），不会被静默复用、迁移或删除；升级后请显式执行一次 `refresh_vid_embeddings_tool(confirm=True)`（或在 HugeGraph-AI 侧重建 VID 索引）。

## License

Apache License 2.0
