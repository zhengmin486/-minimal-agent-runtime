# Minimal Agent Runtime

一个不依赖 Agent 编排框架的轻量级 Agent Runtime。模型负责选择工具，Agent Loop、工具注册与执行、Session 持久化、上下文管理、长期记忆和执行追踪均由本项目实现，不使用 LangGraph、OpenHands、OpenClaw、PI 等框架替代核心执行流程。

## 项目功能

- **Agent Loop**：接收用户消息、调用模型、执行工具、将工具结果交回模型，直到生成最终回答。
- **工具注册中心**：使用 JSON Schema 描述工具，支持递归参数校验、Session 级上下文和可选超时。
- **文件工具与人工审批**：提供 `fs_read`、`fs_write`，通过工作区路径围栏限制文件访问；写入操作需要人工审批。
- **Session 持久化**：使用 SQLite 保存会话和消息，支持按 `user_id` 区分用户。
- **上下文管理**：同时设置消息数和估算 Token 预算，对较早轮次进行规则摘要，并截断过长的工具结果。
- **长期记忆**：按用户隔离记忆；每次进入 Agent Loop 时，在首次模型调用前检索一次，并注入独立的 System 消息块。
- **模型适配**：支持 OpenAI 兼容的 Chat Completions 接口，包含 URL 安全检查、密钥脱敏、有限重试和工具调用参数解析。
- **执行追踪**：将 Agent 和工具执行事件持久化到 SQLite，并提供查询接口。
- **自动化测试**：使用确定性的模拟 LLM，不需要真实 API Key 即可运行测试。

## 运行方式

环境要求：Python 3.11 或更高版本。

```bash
python -m venv .venv
# Windows PowerShell
.venv\\Scripts\\Activate.ps1
# macOS / Linux
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
# 在 .env 中填写 LLM_API_KEY、LLM_MODEL、LLM_BASE_URL
uvicorn app.main:app --reload
```

服务默认监听 `http://127.0.0.1:8000`，接口文档地址为 `/docs`。

## 配置项

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容接口地址；普通 HTTP 仅允许回环地址。 |
| `LLM_API_KEY` | 空 | 模型 API Key，不要提交真实密钥；`.env` 已加入 Git 忽略。 |
| `LLM_MODEL` | `gpt-4o-mini` | 模型标识。 |
| `DATABASE_PATH` | `data/agent.db` | SQLite 数据库路径，保存会话、消息、记忆、待办和 Trace 事件。 |
| `MAX_TOOL_ROUNDS` | `5` | 每条用户消息允许的最大工具调用轮数。 |
| `MAX_CONTEXT_MESSAGES` | `20` | 发送给模型的最大历史消息数。 |
| `MAX_CONTEXT_TOKENS` | `3000` | 整体提示词的估算 Token 预算。 |
| `MEMORY_TOP_K` | `3` | 每轮最多召回的记忆条数。 |
| `LLM_MAX_RETRIES` | `2` | 可重试模型请求的最大重试次数。 |
| `LLM_TIMEOUT` | `45` | 单次模型请求超时时间，单位为秒。 |
| `WORKSPACE_ROOT` | `data/workspace` | `fs_read` / `fs_write` 的工作区根目录，工具路径不能越界。 |
| `APPROVAL_TTL_SECONDS` | `600` | 待处理审批的有效期，单位为秒。 |

## API 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | 服务健康检查。 |
| `POST` | `/sessions` | 创建会话，可选传入 `user_id`。 |
| `GET` | `/sessions` | 查询会话，可按 `user_id` 筛选。 |
| `GET` | `/sessions/{session_id}` | 查看会话及其持久化消息。 |
| `DELETE` | `/sessions/{session_id}` | 删除会话及其消息。 |
| `POST` | `/sessions/{session_id}/messages` | 发送消息并执行 Agent Loop；返回回答、停止原因、工具轮数和 Trace ID，审批挂起时还会返回审批 ID。 |
| `POST` | `/sessions/{session_id}/resume` | 审批完成后，继续执行被挂起的轮次。 |
| `GET` | `/sessions/{session_id}/approvals` | 查询会话的审批记录。 |
| `POST` | `/approvals/{approval_id}/decision` | 批准或拒绝待处理审批；重复决定或审批过期会返回 409。 |
| `GET` | `/sessions/{session_id}/traces` | 查询会话 Trace，可按 `trace_id` 和数量限制筛选。 |
| `GET` | `/users/{user_id}/memories` | 查询指定用户的长期记忆。 |
| `POST` | `/users/{user_id}/memories` | 手动写入一条长期记忆。 |

会话处于审批挂起状态时，新的普通消息会被拒绝并返回 HTTP 409；需要先完成审批，再调用 `resume`。

## 核心设计

### Agent Loop 与工具调用

`AgentRuntime.run(session_id, user_text)` 的主要流程：

1. 加载 Session；Session 不存在时，在调用模型前抛出 `SessionNotFoundError`，并生成本轮 `trace_id`。
2. 保存用户消息，记录本轮新增消息的起始 ID。
3. 根据 Session 所属用户检索长期记忆。
4. 通过 `ContextBuilder` 组装系统提示词、记忆块、压缩摘要和近期对话。
5. 最多执行 `MAX_TOOL_ROUNDS + 1` 次模型调用。模型未请求工具时保存最终回答；模型请求工具时保存工具调用消息、执行工具、保存工具结果，再继续调用模型。
6. 达到工具轮数上限时停止继续执行工具，使用不落库的临时指令请求模型整理最终回答；该请求失败时使用固定文案兜底，并返回 `stop_reason="max_tool_rounds"`。
7. 模型请求失败时，删除本轮用户消息之后新增的所有消息，避免 Session 留下不完整对话；随后记录 `agent.failed` 并抛出异常。

未知工具、参数校验失败、处理函数异常、工具超时和模型返回的非法 JSON 参数，会转换为 Tool Message 返回给模型，不会直接导致整个 Agent Loop 崩溃。

模型适配器会解析普通文本、`reasoning_content` / `reasoning` 和工具调用。思考内容会保存在消息中供调试查看，但在重新构造模型上下文时会被剥离。

### 工具注册与执行

`ToolRegistry` 使用 `ToolDefinition(name, description, parameters, handler, needs_context, timeout_seconds)` 描述工具，并生成 OpenAI 格式的工具 Schema。

参数校验支持类型（包括类型列表）、枚举、数值范围、字符串长度、必填字段、对象属性、额外属性限制、数组元素及数组长度限制。校验错误会指出具体参数路径。

需要请求上下文的工具通过 `ToolContext(session_id, user_id, memory)` 获取数据。内置工具包括：

- `calculator`：基于 AST 的算术计算，不使用 `eval`。
- `search`：从确定性的本地模拟语料中检索。
- `todo`：按 Session 隔离待办；配置数据库时使用 SQLite 持久化。
- `remember`：写入当前用户的长期记忆。
- `fs_read` / `fs_write`：在指定工作区内读取和写入文件。

工具超时通过守护线程和 `join(timeout)` 实现。超时后 Runtime 停止等待并返回 `ToolTimeoutError`，但 Python 无法强制终止已经运行的线程，因此底层处理函数仍可能继续执行。

### 人工审批与工作区路径围栏

`fs_write` 设置为需要人工审批，不能由模型直接执行。审批流程如下：

1. Runtime 执行到需要审批的工具调用时，暂停当前轮次；此前已执行的低风险调用会保留，当前及后续待处理调用进入挂起状态。
2. `ApprovalStore.create` 保存待审批记录，并根据工具名和规范化参数生成 SHA256 动作指纹。
3. Session 的 `pending_state` 保存 Trace ID、轮次、工具调用、审批 ID 和剩余调用等恢复信息。
4. 审批决定通过条件更新（CAS）完成，确保一条审批只能决定一次。
5. `resume` 会重新校验动作指纹；批准后通过 CAS 将审批从 `approved` 更新为 `consumed`，再执行工具；拒绝时则补齐工具错误消息，让模型继续处理。
6. 同一轮中还有其他需要审批的工具调用时，会再次挂起，全部处理后再继续 Agent Loop。

工作区路径通过 `Workspace.resolve` 解析并检查最终路径是否仍位于工作区根目录内，拒绝绝对路径、目录穿越和符号链接逃逸。

### Session 与数据持久化

SQLite 保存会话和消息：

- `sessions(id, user_id, created_at, updated_at, pending_state)`
- `messages(id, session_id, payload, created_at)`

消息按 Session 保存，不同 Session 的对话历史互相隔离。普通对话可在同一 `session_id` 下继续；审批挂起的会话则必须通过审批和 `resume` 流程恢复。项目也包含对早期数据库结构的迁移处理。

### 长期记忆

长期记忆与对话历史分开保存，记录位于 `memories(id, user_id, content, metadata, created_at)`。

- **写入**：模型可以调用 `remember` 工具写入；也可以通过 `POST /users/{user_id}/memories` 手动写入。
- **召回时机**：每次执行进入 Agent Loop 时，在第一次模型调用前按当前用户和本轮用户输入检索一次；同一轮后续模型调用共用这批召回结果。
- **检索方式**：使用词项重叠打分，不依赖向量数据库。英文按单词切分，中文按连续字符构造二元组；与查询没有词项重叠的记忆不会被召回，同分时优先返回较新的记录。
- **注入位置**：检索结果作为独立的 `system` 消息块，放在系统提示词之后、压缩摘要和对话历史之前。用户原始消息不会被改写。

### 上下文管理与压缩

`ContextBuilder.build(system_prompt, history, memory_items)` 不修改数据库中的原始历史，按以下顺序构造上下文：

1. 按每条 `user` 消息划分对话轮次，确保 assistant 的 `tool_calls` 与对应工具结果不会被拆开。
2. 从最新轮次向前保留历史，同时受 `MAX_CONTEXT_MESSAGES` 和 `MAX_CONTEXT_TOKENS` 两个预算约束；最新一轮始终完整保留，即使单独超过预算。
3. 对较早且无法完整保留的轮次生成规则摘要，每轮一行，摘要按字符数限制；不额外调用 LLM。
4. 对保留轮次中过长的 Tool Message 截断，并添加截断标记。
5. 将长期记忆块放在系统提示词之后。
6. 从发送给模型的消息中剥离 `reasoning` 字段。

Token 数量通过字符估算：中文字符按每字一个 Token 估算，其他字符按每四个字符一个 Token 估算，并为每条消息增加固定开销。因此预算是近似值，不等同于模型服务商的实际 Token 统计。构造结果会记录消息数量、历史数量、摘要轮数、截断消息数、记忆条数和 Token 估算值，并写入 Trace。

### 可观测性与 Trace

每轮执行都会生成 `trace_id`，通过 `TraceSink` 发出事件。`CompositeTrace(LoggingTrace(), SQLiteTraceStore(db))` 同时写入日志和 SQLite 的 `trace_events` 表。

事件包括 `agent.started`、`memory.retrieved`、`context.built`、`llm.requested`、`llm.completed`、`llm.failed`、`tool.started`、`tool.completed`、`tool.failed`、`agent.max_tool_rounds`、`agent.completed` 和 `agent.failed`。每条事件包含 `trace_id` 和 `session_id`，可通过会话 Trace 查询接口按轮次检索。

### 异常处理

| 场景 | 处理方式 |
|---|---|
| API Key 缺失或 Base URL 不合法 | 返回配置错误，对应 HTTP 503。 |
| 不可重试的模型服务 HTTP 4xx | 转换为 `LLMRequestError`，对应 HTTP 502，不再重试。 |
| 模型服务 HTTP 408/409/429/5xx 或传输错误 | 按当前配置进行有限次指数退避重试，耗尽后返回 HTTP 502。 |
| 模型响应结构异常 | 转换为 `LLMRequestError`，对应 HTTP 502。 |
| 模型返回无法解析的工具参数 | 转换为工具错误消息，交给模型继续处理。 |
| 未知工具、参数错误、处理函数异常或超时 | 生成 Tool Message，并记录工具失败 Trace。 |
| 达到工具轮数上限 | 尝试生成收尾回答，返回 `max_tool_rounds`。 |
| 请求需要审批的工具 | 挂起当前轮次，返回 `waiting_approval` 和审批 ID。 |
| 审批挂起期间提交新消息 | 返回 HTTP 409，要求先处理审批。 |
| 审批仍待处理、过期、已消费或指纹不匹配 | 拒绝恢复，返回 HTTP 409。 |
| Session 不存在 | 返回 HTTP 404。 |
| 用户消息写入后模型调用失败 | 回滚本轮新增消息，记录失败 Trace 后返回错误。 |

### 与 Agent Command Center（ACC）的关系

本项目选择性复用了作者自有 ACC 独立 Agent Runtime 中可迁移的实现模式，同时保持自身项目的独立性：

- `app/llm/openai_compatible.py` 中的服务地址校验和密钥脱敏逻辑，参考并改造自 ACC 的 `_normalize_endpoint` 和 `_redact`。
- `app/agent/approvals.py` 与 `app/agent/runtime.py` 中的审批流程，采用了动作指纹、一次性 CAS 决定与消费、TTL、挂起和恢复等机制。
- `app/tools/builtin.py::Workspace` 的路径围栏沿用了 ACC 的工作区边界原则：解析最终路径，再拒绝工作区根目录以外的访问，包括符号链接逃逸。
- 工具注册和执行循环使用本项目自己的接口，不依赖 ACC 的数据库或命令行。
- ACC 专属的数据表、命令行、多 Agent 协调、移动端审批桥接和工作区补丁账本没有移入本项目。

这是对可复用实现模式的选择性吸收，并非整体复制 ACC Runtime。

## 测试

运行全部测试：

```bash
pytest
```

测试使用 `tests/helpers.py::ScriptedLLM` 作为确定性模拟模型，不需要 API Key，也不需要访问外部网络。

| 测试文件 | 覆盖范围 |
|---|---|
| `test_runtime.py` | 普通回答、单轮及多轮工具调用、并行工具调用、工具错误、非法 JSON 参数、最大轮次收尾与兜底、模型失败回滚、未知 Session、思考内容保存与剥离、记忆召回、Trace 事件。 |
| `test_context.py` | Token 估算、轮次分组、消息数与 Token 预算、最新轮次保留、规则摘要、摘要长度限制、工具结果截断、记忆块位置、思考内容剥离。 |
| `test_memory.py` | 空记忆存储、用户隔离、空内容校验、词项重叠排序、中文二元组检索、数量限制和持久化。 |
| `test_tools.py` | 内置工具、记忆工具注册、计算器安全性、模拟搜索、待办隔离与持久化、递归 Schema 校验、超时和上下文要求。 |
| `test_session_store.py` | 跨存储实例持久化、未知 Session、按用户查询、级联删除、尾部消息回滚和默认用户。 |
| `test_api.py` | 会话创建与恢复、404、会话列表与删除、Trace 接口、记忆接口与召回、502 错误回滚、审批完整流程和异常状态。 |
| `test_openai_adapter.py` | 地址校验、密钥脱敏、响应解析、非法参数处理、异常响应结构、重试、401 不重试和重试耗尽。 |
| `test_trace.py` | SQLite Trace 持久化、筛选、数量限制、组合写入和空 Trace。 |
| `test_approvals.py` | 动作指纹稳定性、审批状态机、CAS 决定与消费、过期、记录不存在和 Session 隔离。 |
| `test_workspace_tools.py` | 工具注册、审批要求、文件读写、路径穿越、绝对路径、符号链接逃逸、文件大小和编码限制。 |
| `test_runtime_approval.py` | 审批挂起、批准与恢复、拒绝处理、未决定时恢复、新消息拦截、指纹篡改、低风险工具先执行和多次审批。 |

## 项目结构

```
app/
  main.py                    FastAPI 入口与 HTTP 接口
  core/config.py             环境配置
  agent/
    models.py                工具调用、模型响应和运行结果
    runtime.py               Agent Loop、工具分发、回滚与停止原因
    context.py               对话轮次、预算、压缩与记忆块
    session_store.py         SQLite 会话与消息持久化
    memory.py                记忆存储协议与 SQLite 实现
    approvals.py             审批存储、动作指纹、CAS 与 TTL
  llm/
    base.py                  模型客户端协议与错误类型
    openai_compatible.py     Chat Completions 适配与响应解析
  tools/
    registry.py              工具定义、注册、参数校验与超时
    builtin.py               内置工具
  observability/trace.py     Trace 接口、日志与 SQLite 存储
docs/
  第四题-Agent幂等与重试机制.md
  项目问题与解决方案.md
  AI Prompt 与问题解决记录.md
tests/                       自动化测试
```

## 已知限制

- Token 数量采用字符估算，不是模型服务商的精确 Token 计数。
- 上下文压缩采用确定性规则摘要，不额外调用 LLM；后续可从 `_summarize_turns` 扩展为模型摘要。
- 记忆检索采用词项和中文二元组重叠，不是向量检索；`MemoryStore` 为后续替换检索后端保留了接口。
- 工具超时只能停止等待，无法强制终止已经运行的 Python 线程。
- SQLite 每次操作使用短连接，适合当前单进程项目，不适合高并发写入场景。
- `:memory:` 仅适用于单个存储实例；运行完整应用时应使用文件数据库。
- 审批消费与工具结果写入是分开的操作。如果进程在审批消费后、工具消息写入前崩溃，Session 会保留指向已消费审批的挂起状态；再次恢复会返回 409，而不会自动重放可能产生副作用的工具。此时需要检查会话状态并开启新一轮处理。
