# Minimal Agent Runtime（最小化 Agent 运行时）

一个不依赖 Agent 编排框架实现的轻量级 Agent 运行时。

工具选择由大语言模型（LLM）决定；Agent Loop、工具注册、Session 持久化、上下文策略、长期记忆和 Trace 均由本项目自行实现，不使用 LangGraph、OpenHands、OpenClaw、PI 等框架替代核心执行流程。

## 提交材料（HR 可直接查看）

- [项目说明与运行方式（README）](README.md)：项目功能、技术方案、运行方法和测试情况。
- [第四题：Agent 幂等与重试机制](docs/第四题-Agent幂等与重试机制.md)：笔试题完整回答，包含设计思路、仓库实现和后续改进。
- [项目问题与解决方案](docs/项目问题与解决方案.md)：开发过程中遇到的问题、处理方式及验证结果。
- [AI Prompt 与问题解决记录](docs/AI Prompt 与问题解决记录.md)：代表性 Prompt、协作分工、方案取舍、问题解决过程及人工验证。

## 项目范围与功能

- Agent Loop：接收用户消息 → 模型响应 → 执行工具 → 模型根据工具结果继续处理 → 返回最终回答。
- 工具注册中心：提供 JSON Schema 定义、递归参数校验、Session 级上下文和可选超时控制。
- 带工作区路径围栏的文件工具（`fs_read`、`fs_write`），以及参考 ACC 设计改造的人工审批流程：需要审批的工具调用会挂起当前轮次（`waiting_approval`），审批与动作指纹绑定，通过 CAS 保证只能决定一次、消费一次，随后由 `resume` 接续原轮次。
- 基于 SQLite 的独立 Session，支持持久化与继续对话，并按 `user_id` 区分用户。
- 上下文构建：同时限制消息数量和 Token 预算，对较早轮次进行规则摘要，并截断过长的工具结果。
- 按用户隔离的长期记忆：每次进入 Agent Loop 时、首次调用模型前检索，并以带边界标记的 System 消息块注入上下文。
- 兼容 OpenAI Chat Completions 协议的模型适配器，包含 URL 安全检查、凭据脱敏、请求重试和宽容的工具调用解析。
- 持久化工具调用 Trace，并提供查询接口。
- 使用确定性 Mock LLM 编写测试，运行测试套件不需要 API Key。

## 快速开始

需要 Python 3.11 或更高版本。

```bash
python -m venv .venv
# Windows PowerShell：.venv\Scripts\Activate.ps1
# macOS / Linux：source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env   # 然后填写 LLM_API_KEY / LLM_MODEL / LLM_BASE_URL
uvicorn app.main:app --reload
```

API 默认监听 `http://127.0.0.1:8000`，交互式接口文档位于 `/docs`。

## 配置项

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.openai.com/v1` | 兼容 OpenAI 协议的 API 基础地址。仅允许回环地址使用普通 HTTP。 |
| `LLM_API_KEY` | empty | API 密钥。不要提交真实密钥；`.env` 已加入 Git 忽略规则。 |
| `LLM_MODEL` | `gpt-4o-mini` | 模型标识。 |
| `DATABASE_PATH` | `data/agent.db` | 用于保存 Session、消息、记忆、待办事项和 Trace 事件的 SQLite 文件。 |
| `MAX_TOOL_ROUNDS` | `5` | 每条用户消息允许的最大工具调用轮数。 |
| `MAX_CONTEXT_MESSAGES` | `20` | 发送给模型的最大历史消息数。 |
| `MAX_CONTEXT_TOKENS` | `3000` | 整个 Prompt 的近似 Token 预算。 |
| `MEMORY_TOP_K` | `3` | 每轮最多召回的记忆条数。 |
| `LLM_MAX_RETRIES` | `2` | 遇到可重试的模型服务错误时的重试次数（408/409/429/5xx、传输错误）。 |
| `LLM_TIMEOUT` | `45` | 单次模型请求超时时间（秒）。 |
| `WORKSPACE_ROOT` | `data/workspace` | `fs_read` / `fs_write` 的工作区根目录；工具路径不能越过该目录。 |
| `APPROVAL_TTL_SECONDS` | `600` | 审批保持可决定、可消费状态的有效时间。 |

## API 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | 进程健康检查。 |
| `POST` | `/sessions` | 创建 Session。请求体可选：`{"user_id": "alice"}`。 |
| `GET` | `/sessions` | 列出 Session；可选使用 `?user_id=` 筛选。 |
| `GET` | `/sessions/{session_id}` | 查看 Session 及其持久化消息。 |
| `DELETE` | `/sessions/{session_id}` | 删除 Session 及其消息。 |
| `POST` | `/sessions/{session_id}/messages` | 提交 `{"message": "..."}` 并运行 Agent Loop。返回 `reply`、`stop_reason`、`tool_rounds`、`trace_id`；挂起审批时还会返回 `approval_id`。Session 等待审批期间提交新消息会返回 409。 |
| `POST` | `/sessions/{session_id}/resume` | 审批决定完成后，继续执行因 `stop_reason="waiting_approval"` 而挂起的轮次。 |
| `GET` | `/sessions/{session_id}/approvals` | 列出 Session 的审批记录（参数、指纹、状态和时间戳）。 |
| `POST` | `/approvals/{approval_id}/decision` | 决定待处理的审批：`{"approved": true, "approver": "alice"}`。审批只能决定一次；已决定或已过期时返回 409。 |
| `GET` | `/sessions/{session_id}/traces` | 查询 Session 的 Trace 事件；可选使用 `?trace_id=` 和 `?limit=` 筛选。 |
| `GET` | `/users/{user_id}/memories` | 列出指定用户的长期记忆。 |
| `POST` | `/users/{user_id}/memories` | 手动保存一条记忆：`{"content": "..."}`。 |

## 项目结构

```
app/
  main.py                    FastAPI 应用组装与 HTTP 接口
  core/config.py             环境配置
  agent/
    models.py                工具调用、模型响应和运行结果的数据结构
    runtime.py               Agent Loop、工具分发、回滚和停止原因
    context.py               轮次分组、预算控制、上下文压缩和记忆块
    session_store.py         SQLite Session 与消息持久化
    memory.py                MemoryStore 协议与 SQLite 实现
    approvals.py             审批存储：动作指纹、CAS 决定和有效期
  llm/
    base.py                  LLMClient protocol and error types
    openai_compatible.py     Chat Completions 适配器与响应解析
  tools/
    registry.py              工具定义、注册中心、参数校验和超时控制
    builtin.py               计算、搜索、待办、记忆读写和工作区文件工具
  observability/trace.py     Trace 接口、日志 Trace 和 SQLite Trace 存储
docs/
  第四题-Agent幂等与重试机制.md  笔试第四题：Agent 幂等与重试机制
  项目问题与解决方案.md          开发问题、处理方式与验证结果
  AI Prompt 与问题解决记录.md    AI Prompt 与问题解决记录及问题解决过程
tests/                       使用脚本化 Fake LLM 的 Pytest 测试集
```

## 设计说明

### Agent Loop 与工具调用

`AgentRuntime.run(session_id, user_text)` 执行流程如下：

1. 加载 Session（如果不存在，在调用模型前抛出 `SessionNotFoundError`），并生成 `trace_id`。
2. 保存用户消息，并记录对应的数据行 ID。
3. 根据用户身份和本轮输入召回长期记忆（`memory.retrieve`）。
4. 使用 `ContextBuilder` 构建上下文，包括 System Prompt、记忆块、压缩摘要和最近的对话轮次。
5. 最多进行 `MAX_TOOL_ROUNDS + 1` 次模型调用：
   - 调用 `llm.complete(messages, tools=self.tools.schemas())`。
   - 如果模型没有提出工具调用，则保存 Assistant 回答并返回 `stop_reason="completed"`。
   - 如果模型提出工具调用但已达到轮数上限，则优雅收尾：发出 `agent.max_tool_rounds` 事件，使用 `tools=[]` 和一条临时收尾指令再次请求模型（该指令不持久化）；如果收尾调用失败，则返回固定兜底文案，最终以 `stop_reason="max_tool_rounds"` 结束。
   - 否则保存 Assistant 工具调用消息，执行本轮请求的工具，为每次调用分别保存一条 `role="tool"` 消息，然后继续循环。
6. 如果模型调用抛出 `LLMRequestError`，则回滚整轮：通过 `delete_messages_from` 删除本轮用户消息之后写入的所有消息（包括本轮前几次工具交互产生的 Assistant/Tool 记录），发出 `agent.failed` Trace，然后重新抛出异常。API 将其映射为 HTTP 502，Session 历史保持一致。

工具失败不会直接终止 Agent Loop。未知工具、Schema 校验失败、处理函数异常、超时以及模型返回的 JSON 参数格式错误，都会转换为 `{"error": "..."}` 形式的 Tool Message，让模型看到失败原因并决定如何调整。参数格式错误会由适配器记录在 `ToolCall.argument_error` 中，不会执行工具；原始错误字符串仍保留在持久化的 Assistant 消息中，便于排查。

模型的思考字段（例如 DeepSeek/Qwen 返回的 `reasoning_content` 或 `reasoning`）会被解析到 `AssistantTurn.reasoning`，并保存在 Assistant 消息中供检查；`ContextBuilder` 会在再次发送给模型前将其剥离。

### 工具注册中心

`ToolRegistry` 保存 `ToolDefinition(name, description, parameters, handler, needs_context, timeout_seconds)`。`schemas()` 对外提供 OpenAI 风格的函数 Schema，由模型决定调用哪个工具。

`execute(name, arguments, context)` 会根据内置工具使用到的 JSON Schema 子集递归校验参数，支持： `type` (including type lists), `enum`, `minimum`/`maximum`, `minLength`/`maxLength`, `required`, `properties`, `additionalProperties`, array `items`/`minItems`/`maxItems`. Errors use a small hierarchy rooted at `ToolError`: `ToolNotFoundError`, `ToolArgumentError`, `ToolTimeoutError`, `ToolExecutionError`.

需要请求级数据的工具声明 `needs_context=True`，并接收 `ToolContext(session_id, user_id, memory)`。 `todo` 使用该上下文将待办事项限定在当前 Session 内（配置数据库路径时由 SQLite 持久化）；`remember` 使用该上下文为当前用户写入长期记忆。 `timeout_seconds` 会在守护线程中执行处理函数，超过时限后返回 `ToolTimeoutError`（Python 线程无法被强制终止，超时只能停止等待）。

内置工具包括： `calculator` (AST-based arithmetic, no `eval`), `search` (deterministic local mock corpus), `todo` (per-session list), `remember` (registered only when a memory store is configured), plus the workspace tools below.

### 需要审批的工具与工作区路径围栏（参考 ACC 改造）

设置 `WORKSPACE_ROOT` 后会注册两个工作区文件工具：

- `fs_read(path)`: 读取工作区内的 UTF-8 文本文件（最大 64 KB）。
- `fs_write(path, content)`: 写入 UTF-8 文件，必要时创建父目录；该工具设置 `requires_approval=True`，必须经过人工审批。

两个工具都会经过 `Workspace.resolve`：拒绝绝对路径，解析路径时跟随符号链接，并检查最终目标仍位于工作区根目录内，因此无法通过 `../` 或符号链接逃逸。

`fs_write` 不会被直接执行。审批流程参考 ACC 的动作指纹审批机制，并简化为单 Agent 场景：

1. `run()` 遇到需要审批的工具调用时，之前的低风险调用已经执行并保存；当前需要审批的调用及其后续调用保持待处理状态。
2. `ApprovalStore.create` 创建一条 `pending` 审批记录，设置 `expires_at = now + APPROVAL_TTL_SECONDS`，并生成**动作指纹**：`sha256(tool_name + "\n" + canonical_json(arguments))`（参数键排序、使用紧凑分隔符）。批准某一次写入，不会授权另一组不同参数的写入。
3. `sessions.pending_state` 保存 `{trace_id, round_index, tool_rounds, user_text, approval_id, remaining_calls}`；Runtime 返回 `stop_reason="waiting_approval"` 和 `approval_id`。处于挂起状态的 Session 拒绝新消息并返回 409。
4. `POST /approvals/{id}/decision` 使用带条件的 UPDATE（CAS）：`status='pending' AND expires_at > now`。重复决定或审批过期都会返回 409。
5. `POST /sessions/{id}/resume` 检查审批状态，并重新计算待处理调用的指纹（如果挂起状态被篡改，则返回 409）：
   - `approved`：`ApprovalStore.consume` 通过 CAS 将 `approved` 更新为 `consumed`（只有一次恢复能够执行该工具），随后执行工具并保存对应的 `tool` 消息；再处理剩余调用。如果又遇到需要审批的调用，则创建新审批并再次挂起，整个过程沿用同一个 `trace_id`。
   - `rejected`：不执行工具，而是保存 `{"error": "Tool call rejected by approver: ..."}` 形式的 `tool` 消息，保证工具调用协议完整，再让模型根据拒绝结果继续处理。
   - `pending` / `consumed` / 已过期 / 指纹不匹配：返回 409。
6. 所有待处理调用解决后，清空 `pending_state`，从 `round_index + 1` 继续循环，并沿用原来的 `tool_rounds` 计数。

Trace 事件包括： `approval.requested`, `approval.decided` (emitted by the API), `approval.consumed`, `tool.rejected`, `agent.resumed`; all share the turn's `trace_id`.

### Session 存储与恢复

SQLite 数据表：

- `sessions(id, user_id, created_at, updated_at)`
- `messages(id, session_id, payload, created_at)` with `payload` holding the OpenAI-format message JSON and a cascade delete on the session.

`append_message` 返回新插入消息的行 ID，并更新 `sessions.updated_at`。`delete_messages_from(session_id, message_id)` 用于回滚 Session 消息尾部。对于早期脚手架创建的数据库，如果缺少 `user_id` 或 `updated_at`，会通过 `PRAGMA table_info` 检查并使用 `ALTER TABLE` 迁移。

由于消息按 Session 持久化，进程重启后仍可通过相同的 `session_id` 继续普通对话，Runtime 会在调用模型前重新加载历史记录。需要注意：如果 Session 正处于审批挂起状态，必须先完成审批并调用 `/resume`，不能直接提交新消息。不同 Session（以及不同用户）的消息互相隔离。

### 长期记忆（Memory）

长期记忆与对话历史分开存储：

- **写入**：模型可以调用 `remember` 工具（配置 `SQLiteMemoryStore` 时注册）保存长期有效的事实或偏好；也可以通过 `POST /users/{user_id}/memories` 手动写入。记录保存在 `memories(id, user_id, content, metadata, created_at)` 中。
- **召回**：每次进入 Agent Loop 时，在首次调用模型之前执行一次 `memory.retrieve(query=user_text, user_id=session.user_id, limit=MEMORY_TOP_K)`。同一轮内部如果发生多次模型调用，会复用这次召回的结果。
- **排序**：不依赖额外检索库，按词项重叠程度打分。拉丁字符按单词切分，连续中文字符按重叠二元组切分（SQLite 默认分词器对中文支持有限）。与查询没有共同词项的记忆不会被召回；得分相同时优先返回较新的记录。
- **注入位置**：召回结果以边界明确的 `role="system"` 消息块插入，位置在 System Prompt 之后、压缩摘要和对话历史之前：

```
<memory>
为当前用户召回的相关长期记忆：
- [<id prefix>] <content>
</memory>
```

不会修改用户原始消息。未配置记忆后端时，使用 `EmptyMemoryStore` 作为明确的空实现。

### 上下文管理与压缩

`ContextBuilder.build(system_prompt, history, memory_items)` 不会修改持久化的原始历史记录。处理策略如下：

1. **轮次分组**：以每条 `user` 消息作为新轮次的起点，确保 Assistant 的 `tool_calls` 消息始终与对应的 `tool` 结果保留在同一轮。
2. **预算控制**：从新到旧保留完整轮次，同时满足 `MAX_CONTEXT_MESSAGES` 消息数量和 `MAX_CONTEXT_TOKENS` 近似 Token 预算（包含 System Prompt 和记忆块）。最新一轮始终原样保留，即使它单独就超过预算。
3. **压缩**：无法完整保留的较早轮次会被替换为规则生成的摘要，每轮一行（`User: ... | Assistant: ... | Tools: name(args); result: ...`），总长度受 `summary_max_chars` 限制。优先保留较新的旧轮次；单行超预算时会截断，而不是直接丢弃。摘要以带固定标题的 `role="system"` 消息插入。
4. **截断**：保留轮次中超过 `max_tool_content_chars`（默认 1200 字符）的 `tool` 消息会被截断，并添加 `... [truncated]` 标记。
5. **记忆块**：按前文所述位置插入召回的长期记忆。
6. **思考字段剥离**：发送给模型的所有消息都会移除 `reasoning` 字段。

不同类型消息的持久化与上下文处理方式如下：

| 消息类型 | 是否持久化 | 是否发送给模型 | 超出预算时的处理 |
|---|---|---|---|
| `system` Prompt | 否（来自配置） | 是，放在最前 | 不丢弃 |
| 记忆块 | 保存在 `memories` | 是，位于 System Prompt 之后 | 受 `MEMORY_TOP_K` 限制 |
| `user` / `assistant` 文本 | 是 | 最近轮次原样发送 | 较早轮次生成摘要 |
| `assistant` `tool_calls` | 是 | 与所属轮次一起保留 | 较早轮次生成摘要 |
| `tool` 结果 | 是 | 与所属轮次一起保留 | 较早轮次生成摘要；保留轮次中过长的结果会被截断 |
| `assistant.reasoning` | 是 | **否** | 发送前剥离 |
| 压缩摘要 | 否 | 是，作为 `system` 消息发送 | 每次调用时重新生成 |

`estimate_tokens` 用于估算 Token 数量：每个中日韩字符按 1 个 Token 计算，其他字符每 4 个按 1 个 Token 计算，每条消息额外增加 4 个 Token 开销。该方法避免引入分词器依赖，因此预算只是近似值，并非模型服务商的精确计数。`BuiltContext.stats` 会记录 `message_count`、`history_count`、`dropped_messages`、`summarized_turns`、`truncated_messages`、`memory_items`、`token_estimate` 和 `compressed`，Runtime 会通过 `context.built` Trace 记录这些指标。

### 可观测性与 Trace

每次运行都会通过 `TraceSink` 发出事件。`CompositeTrace(LoggingTrace(), SQLiteTraceStore(db))` 同时写入日志并持久化到 `trace_events(id, trace_id, session_id, event, payload, created_at)`。事件包括： `agent.started`, `memory.retrieved`, `context.built`, `llm.requested`, `llm.completed`, `llm.failed`, `tool.started`, `tool.completed`, `tool.failed`, `agent.max_tool_rounds`, `agent.completed`, `agent.failed`. 每个事件都携带 `trace_id` 和 `session_id`。聊天接口会返回 `trace_id`，可以将其与 `GET /sessions/{session_id}/traces?trace_id=...` 配合使用，查询单轮执行记录。

### 异常处理说明

| 情况 | 处理方式 |
|---|---|
| 缺少 API Key / Base URL 不合法 | `LLMConfigurationError` → HTTP 503 |
| 模型服务返回不可重试的 HTTP 4xx | 携带 `status_code` 的 `LLMRequestError` → HTTP 502，不重试 |
| 模型服务返回 HTTP 408/409/429/5xx 或传输错误 | 按指数退避策略最多重试 `LLM_MAX_RETRIES` 次，仍失败则抛出 `LLMRequestError` → HTTP 502 |
| 模型响应结构异常（缺少 `choices`、`tool_calls` 格式错误） | `LLMRequestError` → HTTP 502 |
| 模型返回无法解析的工具参数 | 不终止整轮：将 `argument_error` 转为工具结果，继续 Agent Loop |
| 未知工具 / 参数错误 / 处理函数异常 / 超时 | 返回 `{"error": ...}` 形式的 Tool Message，继续循环并记录 `tool.failed` Trace |
| 达到工具轮数上限 | 执行优雅收尾，返回 `stop_reason="max_tool_rounds"`，HTTP 200 |
| 请求调用需要审批的工具 | 返回 `stop_reason="waiting_approval"` 和 `approval_id`，HTTP 200 |
| Session 等待审批期间收到新消息 | `PendingApprovalError` → HTTP 409 |
| 恢复时没有待处理状态 / 审批仍待决定 / 已过期 / 已消费 / 指纹不匹配 | `NoPendingApprovalError` / `ApprovalStateError` → HTTP 409 |
| 审批 ID 不存在 | `ApprovalNotFoundError` → HTTP 404 |
| Session 不存在 | `SessionNotFoundError` → HTTP 404（不会写入消息） |
| 用户消息保存后的整轮执行失败 | 回滚本轮消息，记录 `agent.failed` Trace，然后重新抛出异常 |

### 与 Agent Command Center（ACC）的关系

本项目复用了作者在 ACC 独立 Agent 运行时中验证过的部分通用实现思路，同时保持本项目独立，不依赖 ACC 的应用内核。

- `app/llm/openai_compatible.py` 中的服务地址校验和凭据脱敏边界，参考并改造自 ACC 的 `_normalize_endpoint` 与 `_redact` 辅助函数。
- `app/agent/approvals.py` 和 `app/agent/runtime.py` 以精简形式移植了 ACC 的审批核心机制：动作指纹绑定、CAS 单次决定、CAS 单次消费、TTL、`waiting_approval` 挂起和 `resume`。没有引入 ACC 的移动端审批桥接、桌面任务级授权和多 Agent 接管调度。
- `app/tools/builtin.py::Workspace` 中的工作区围栏遵循 ACC 的工作区边界规则：先解析路径，再拒绝所有位于根目录之外的目标（包括符号链接逃逸）。
- 工具注册中心和执行循环通过本项目的新接口暴露，可以脱离 ACC 的数据库和 CLI 独立测试。
- 本项目没有引入 ACC 专属的数据表、CLI 命令、多 Agent 协调、审批桥接、特权协调操作和工作区补丁账本。

这里是选择性复用通用实现，并非整体复制 ACC 运行时。

## 测试

```bash
pytest
```

测试套件使用 `tests/helpers.py::ScriptedLLM` 作为确定性 Fake 模型，因此不需要 API Key，也不需要访问网络。

| 测试文件 | 覆盖内容 |
|---|---|
| `test_runtime.py` | plain answer, single/multi-round tool calls, parallel tool calls in one round, tool errors (unknown tool, bad args, exception, schema violation), malformed JSON arguments, graceful max-round stop + fallback, LLM failure rollback (before and after a tool round), unknown session, reasoning stored but not resent, memory recall injection, `remember` across turns, trace events |
| `test_context.py` | token estimate, turn grouping, message/token budget, newest-turn guarantee, rule-based summary, summary cap, tool-result truncation, memory block placement, reasoning stripping, invalid limits |
| `test_memory.py` | empty store placeholder, per-user isolation, blank-content rejection, overlap ranking, CJK bigram retrieval, limits, persistence |
| `test_tools.py` | default tools, `remember` registration, calculator safety, search mock corpus, per-session todo isolation/persistence, recursive schema validation (required/type/enum/minLength/nested/array), timeout, context requirement |
| `test_session_store.py` | persistence across store instances, unknown session, per-user listing, delete cascade, tail rollback, default user |
| `test_api.py` | create/resume conversation, 404, list/delete sessions, trace endpoint, memory endpoints + recall, 502 mapping with rollback, full approval flow (pause → decision → resume → file written), rejection path, 404/409 errors, one-shot decision |
| `test_openai_adapter.py` | endpoint validation, redaction, response parsing (content/reasoning/tool calls/content blocks), malformed arguments as error, unexpected shapes, retries (429, transport), no retry on 401, retry exhaustion, invalid JSON |
| `test_trace.py` | SQLite trace persistence/filtering/limit, composite fan-out, null trace |
| `test_approvals.py` | fingerprint stability (argument order independent), pending/approved/rejected/consumed state machine, CAS-protected decision and consumption, expiry, not-found, session scoping |
| `test_workspace_tools.py` | registration and `requires_approval`, write/read round trip, missing file, directory target, `../` traversal, absolute path, symlink escape (skipped if the OS refuses symlinks), size limit, non-UTF-8 rejection |
| `test_runtime_approval.py` | pause → approve → resume, rejection becomes tool error, resume before decision, new message while paused, nothing to resume, fingerprint tamper detection, low-risk calls run before pausing, two gated calls pause twice, malformed gated call skips approval |

## 开发记录

- [docs/AI Prompt 与问题解决记录.md](docs/AI Prompt 与问题解决记录.md)：代表性 Prompt、协作分工、方案取舍、问题解决过程及人工验证。
- [docs/项目问题与解决方案.md](docs/项目问题与解决方案.md)：开发过程中发现的问题、处理方式与测试验证。

## 当前限制

- Token 数量为近似估算，并非模型服务商的精确分词结果。
- 上下文压缩采用规则摘要（结果确定，不额外调用 LLM）；后续如需替换为 LLM 摘要，可从 `_summarize_turns` 这一处接入。
- Memory 检索基于词项重叠（单词 + 中文二元组），不是向量检索；`MemoryStore` 是未来接入向量检索后端的接口边界。
- 工具超时只能停止等待守护线程，Python 无法强制终止已经运行的处理函数。
- SQLite 每次操作都会创建短生命周期连接，适合当前单进程笔试项目，不适合高并发写入场景。
- `:memory:` 仅适合单个 Store 实例；运行完整应用时应使用文件路径。
- 审批消费与工具结果写入是分开的操作。如果进程在 `consume` 成功后、工具消息保存前崩溃，Session 会保留指向已消费审批的挂起状态；再次 `resume` 会返回 409，而不会重放可能产生副作用的工具。遇到这种情况，需要检查 Session 状态并开启新一轮任务。
