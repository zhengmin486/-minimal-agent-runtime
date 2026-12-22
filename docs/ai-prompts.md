# 开发过程中使用的 AI Prompt 记录

本次笔试使用 AI 编程工具辅助完成，但核心设计决策、接口边界和最终代码都经过人工审阅与测试验证。下面按阶段记录实际使用的 Prompt（做了归纳整理，保留约束条件）以及人工处理的部分。

---

## 阶段 0：读题与现状盘点

**Prompt（指令）**

> 工作区放 E 盘，克隆仓库后先看题目，不要动代码。读完 README、docs/assignment-and-job-description.md 和现有源码，输出：① 题目要求拆解；② 仓库现状与题目要求的逐项差距；③ 下一步可选项。

**产出**

- 仓库克隆到 `E:\-minimal-agent-runtime`。
- 按「Agent Loop / 工具系统 / Session / Context / 异常与 Trace / 测试 / 提交物 / 安全」整理题目要求。
- 对照源码列出 9 项缺口（Memory 空壳、Context 无压缩、reasoning 未处理、最大轮次直接 raise、trace 不落库、todo 全局状态等）。

**人工确认**

- 确认题目重点：面试会逐行追问实现细节，因此代码要克制、可解释，不追求堆功能。

---

## 阶段 1：参考开源项目调研

**Prompt（指令）**

> 找 GitHub 上可参考的开源项目：既要找同类型「从零实现 Agent Runtime」的项目，也要找成熟框架里可以拆文件看的具体实现。按参考价值分档，说明每个项目对应本题哪个模块、借什么、为什么不能直接引入。

**产出**

- 同类项目：`BIGUOX/MiniAgent-Runtime`（ContextManager 压缩思路、问题记录写法）、`flapBird/MiniAgent`。
- 框架局部实现：`huggingface/smolagents`（agents.py / memory.py / monitoring.py / tool_validation.py）、`openai/openai-agents-python`（run.py、memory/session.py、tracing、retry）、`QwenLM/Qwen-Agent`（FnCallAgent、BaseTool、reasoning_content）、`agentscope-ai/agentscope`（compaction、offload、middleware）。
- Memory 参考：`anthropics/claude-cookbooks` 的 memory_cookbook、`mem0ai/mem0`、`letta-ai/letta`。
- 工具/教学参考：`asg017/sqlite-vec`、`openai/openai-cookbook`、`pguso/ai-agents-from-scratch`、`AptatoX/agent-from-scratch`。

**人工确认**

- 所有框架只读源码、不引入依赖，避免违反「不得使用框架代替核心主流程」。
- 最终只借鉴设计思路（如 turn 分组裁剪、规则摘要、memory 块位置），代码全部按本项目接口重写。

---

## 阶段 2：方案决策

**Prompt（指令）**

> 判断是否需要推翻现有骨架，给出方案对比：保留并重写、彻底推翻、最小修补。说明每个模块的处置和理由。

**产出**

- 方案 A（推荐并采纳）：保留目录分层与 ACC 复用边界，重写/扩展 10 个模块。
- 方案 B：从零重写（丢掉 ACC 复用素材与测试基线）。
- 方案 C：只补缺口（会留下两套不一致逻辑）。

**人工决策**

- 选择方案 A，并要求「不要最小改动观念，接口先定、模块逐个重写」。

---

## 阶段 3：分模块实现

按「基础层 → 存储 → Memory → 工具 → Context → LLM 适配器 → Runtime → API」顺序逐个模块给出约束后实现。

### 3.1 数据模型与配置

> 扩展 `ToolCall`（`argument_error`、`raw_arguments`）、`AssistantTurn`（`reasoning`），新增 `RunResult(reply, stop_reason, tool_rounds, trace_id)`。配置增加 `MAX_CONTEXT_TOKENS`、`MEMORY_TOP_K`、`LLM_MAX_RETRIES`、`LLM_TIMEOUT`，并对非法值抛 `ValueError`。

### 3.2 Trace

> 保留 `TraceSink` 协议、`LoggingTrace`、`NullTrace`，新增 `SQLiteTraceStore`（`trace_id`/`session_id` 单独成列，其余字段存 JSON payload）和 `CompositeTrace`。提供按 session/trace 过滤的查询方法。

### 3.3 Session 存储

> 在 `sessions` 表增加 `user_id`、`updated_at`；`append_message` 返回消息行 id 并更新 `updated_at`；新增 `list_sessions`、`delete_session`、`delete_messages_from`；旧库缺列时用 `PRAGMA table_info` + `ALTER TABLE` 迁移。

### 3.4 Memory

> 实现 `SQLiteMemoryStore`：按 `user_id` 隔离；检索不引入向量库，用词重叠打分（英文按词、中文按 bigram），无重叠不返回、同分按新近度；`save` 拒绝空内容。保留 `EmptyMemoryStore` 占位。

### 3.5 工具系统

> `ToolRegistry` 实现递归 JSON Schema 子集校验（type/enum/minimum/maximum/minLength/maxLength/required/properties/additionalProperties/items/minItems/maxItems），异常分层（`ToolError` → `ToolNotFoundError` / `ToolArgumentError` / `ToolTimeoutError` / `ToolExecutionError`），支持 `needs_context` 注入 `ToolContext` 和 `timeout_seconds` 超时。内置工具：calculator（AST 求值）、search（本地 mock 语料）、todo（按 session 隔离，SQLite 或内存）、remember（配置了 memory 才注册）。

### 3.6 Context

> 重写 `ContextBuilder`：按 user turn 分组；同时受 `max_messages` 与 `max_tokens` 约束；最新 turn 必须完整保留；更早的 turn 生成规则摘要（每条一行：User/Assistant/Tools）；超长 tool 结果截断并标记；memory 以 `<memory>` 块作为 system 消息插在系统提示之后；剥离 `reasoning` 字段；返回 `BuiltContext(messages, stats)`。

### 3.7 LLM 适配器

> 解析 `reasoning_content`/`reasoning`；`content` 支持字符串或分块列表；工具参数 JSON 解析失败或非对象时不抛异常，写入 `ToolCall.argument_error` 并保留原始字符串；`choices` 缺失、`tool_calls` 非列表才抛 `LLMRequestError`；对 408/409/429/5xx 和传输错误做指数退避重试，401 等不重试；错误信息继续脱敏。

### 3.8 Runtime

> 返回 `RunResult`；最大轮次时优雅收尾（`tools=[]` 再问一次模型，失败则用固定文案，`stop_reason="max_tool_rounds"`）；任意异常回滚本轮已写入的消息；工具错误转成 tool 消息继续循环；`argument_error` 不执行工具；每轮发射 trace 事件。

### 3.9 API

> 新增 session 列表/删除、trace 查询、memory 查询/写入端点；ChatResponse 返回 `stop_reason`/`tool_rounds`/`trace_id`；LLM 配置错误 503、请求错误 502、session 不存在 404。

### 3.10 测试

> 按题目要求重写全部测试并新增 trace 测试：覆盖普通问答、单次/多轮/并行工具调用、参数校验与错误、坏 JSON 参数、最大轮次与兜底、LLM 失败回滚、session 隔离/恢复/回滚、context 裁剪/压缩/截断/memory 块/reasoning 剥离、memory 检索、adapter 解析与重试、API 全链路。

**人工审查**

- 逐文件检查错误消息措辞、边界条件（空历史、超预算最新 turn、单行摘要超预算、重试次数与最后一次不 sleep）。
- 测试失败时逐条定位原因，判断是代码问题还是测试替身问题（见 issues 文档第 11、12 条）。

---

## 阶段 4：验证

**命令**

```bash
.venv/Scripts/python.exe -m pytest -q
```

**结果**：83 个用例全部通过（仅剩第三方 Starlette 的弃用警告）。

---

## 阶段 5：文档

> 按题目提交物清单重写 README：运行方式、模块职责、Agent Loop 与 Tool Calling、Session 存储恢复、Memory 召回时机与位置、Context 管理与压缩（含消息类型保留/裁剪表）、Trace、异常处理表、测试覆盖、ACC 复用声明、已知限制。另写 AI Prompt 记录与问题解决记录。

**人工审查**

- 核对 README 中每条描述与代码行为一致（事件名、默认值、表结构、接口路径）。
- 确认没有提交任何真实 API Key；`.env`、`data/`、`.venv/` 均在 `.gitignore` 中。

---

## 阶段 6：参考 ACC 增加特色（审批挂起 + 工作区围栏）

**Prompt（指令）**

> 参考作者的 ACC 项目（Agent Command Center）给这个 minimal runtime 加一个可独立移植、又能落到题目考察点上的特色。先盘点 ACC 里适合移植的机制，给方案对比，说明借什么、去掉什么、为什么。

**产出（方案对比后选 A）**

- 候选：A 审批挂起/恢复 + 工作区围栏文件工具；B 只加 Session 交接包（handoff）；C 两者都做；D 运行态轻记忆（RUNTIME.md）。
- 采纳 A：ACC 的「动作指纹审批、一次性消费、CAS、`waiting_approval` 挂起后 `resume`、工作区围栏」精简后移植；不引入移动审批桥、桌面任务授权、多 Agent 调度、只读观察层。

**分模块实现 Prompt**

> - `app/agent/approvals.py`：`approvals` 表、动作指纹 `sha256(tool_name + "\n" + canonical_json(arguments))`、`pending → approved/rejected → consumed`、决策与消费都用条件 UPDATE（CAS）、TTL。
> - `session_store`：`sessions` 增加 `pending_state` JSON 列（含 `trace_id`、`round_index`、`tool_rounds`、`user_text`、`approval_id`、`remaining_calls`），提供 `set_pending_state`。
> - `tools/builtin.py`：`Workspace.resolve` 围栏（拒绝绝对路径、`../`、symlink 逃逸）；`fs_read`、`fs_write`（`requires_approval=True`）。
> - `runtime.py`：遇到需审批调用先执行前面的低风险调用，再创建审批单并挂起返回 `stop_reason="waiting_approval"`；`resume` 校验指纹与状态、CAS 消费、执行或写入拒绝结果、继续剩余调用与 loop；同轮多个需审批调用逐个挂起；挂起期间拒绝新消息；沿用同一 `trace_id`。
> - `main.py`：`/approvals/{id}/decision`、`/sessions/{id}/resume`、`/sessions/{id}/approvals`，409/404 映射，`ChatResponse.approval_id`。
> - 测试：审批状态机与 CAS、工作区围栏、挂起/恢复全流程（含拒绝、指纹篡改、多调用连续挂起）、API 全链路。

**人工审查**

- 重点检查状态机边界：未决策 resume、已消费 resume、过期、指纹不匹配、挂起期间发新消息。
- 确认拒绝路径也写入 tool 消息（OpenAI 协议要求每个 `tool_call` 必须有响应），否则下一轮请求不合法。
- 确认 README 的 ACC 复用声明同步更新，不再写「不引入 approval flows」。

