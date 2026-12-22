# 问题与解决记录

按发现顺序记录开发过程中遇到的实际问题、原因、处理方式和验证手段。

---

## 1. 最大轮次直接抛异常，Session 留下半截记录

- **现象**：旧 `AgentRuntime.run` 在达到 `max_tool_rounds` 时直接 `raise MaxToolRoundsExceeded`。此时 user 消息、之前轮次的 assistant/tool 消息已经写入 SQLite，但最后一轮 assistant 的 `tool_calls` 没有对应的 `tool` 结果，Session 处于不可继续的不完整状态。
- **处理**：改为优雅收尾。检测到超限后不再执行工具、不写入带 `tool_calls` 的 assistant 消息，而是用 `tools=[]` 加一条临时 system 指令（不落库）再问模型一次，得到最终回答后返回 `stop_reason="max_tool_rounds"`；收尾调用失败则用固定文案兜底。旧异常类保留但不再抛出。
- **验证**：`test_max_tool_rounds_stops_gracefully`、`test_max_tool_rounds_falls_back_when_wrap_up_fails`。

## 2. 模型请求失败后 Session 残留孤立 user 消息

- **现象**：`run()` 先把 user 消息写库再调模型；模型失败抛 `LLMRequestError` 后，这条 user 消息留在历史里，下一次请求会看到重复的用户输入。
- **处理**：`append_message` 返回消息行 id；`run()` 记录本轮第一条消息 id，任何异常时调用 `delete_messages_from(session_id, first_message_id)` 回滚本轮全部写入（包括已执行的工具交换），再发射 `agent.failed` 并重新抛出。清理代码自身异常被吞掉，避免掩盖原始错误。
- **验证**：`test_llm_failure_rolls_back_the_whole_turn`、`test_llm_failure_after_tool_round_rolls_back_everything`、`test_api_maps_llm_failure_to_502_and_rolls_back`。

## 3. 模型返回坏 JSON 工具参数导致整轮 502

- **现象**：旧适配器对 `tool_calls[].function.arguments` 直接 `json.loads`，解析失败或结果不是对象时抛 `LLMRequestError`，整个请求失败；模型本来有机会自我纠正。
- **处理**：适配器改为宽容解析：解析失败时 `arguments={}`、`argument_error` 记录原因、`raw_arguments` 保留原始字符串。Runtime 遇到 `argument_error` 不执行工具，直接生成 `{"error": "Invalid JSON arguments: ..."}` 的 tool 消息回给模型，循环继续；持久化的 assistant 消息保留原始（坏）参数字符串，方便排查。
- **验证**：`test_parse_chat_completion_keeps_malformed_arguments_as_error`、`test_parse_chat_completion_keeps_non_object_arguments_as_error`、`test_malformed_tool_arguments_are_reported_to_model`。

## 4. 思考过程（reasoning_content）未解析，且不能回传给模型

- **现象**：题目要求解析「普通文本 / 思考过程 / 工具调用 / 最终回答」。旧适配器只读 `content` 和 `tool_calls`。另外 OpenAI chat-completions 的 assistant 消息没有 `reasoning` 字段，直接回传会被部分服务端拒绝或浪费上下文。
- **处理**：适配器读取 `reasoning_content` 或 `reasoning` 写入 `AssistantTurn.reasoning`；Runtime 将其保存在 assistant 消息的 `reasoning` 字段（便于调试与接口查看）；`ContextBuilder` 在组装上下文前统一剥离 `reasoning`，不修改原始历史。
- **验证**：`test_parse_chat_completion_reads_content_reasoning_and_tool_calls`、`test_reasoning_is_stored_but_not_sent_back`、`test_reasoning_is_stripped_without_mutating_history`。

## 5. Memory 只有空壳，且中文检索需要额外考虑

- **现象**：`memory.py` 只有 Protocol 和 `EmptyMemoryStore`，没有存储、检索和写入策略。直接上向量库会引入重依赖，且 SQLite 默认分词器对中文几乎不可用。
- **处理**：实现 `SQLiteMemoryStore`：`memories` 表按 `user_id` 隔离；写入走 `remember` 工具（模型自主决定）或 `POST /users/{user_id}/memories`；检索用词重叠打分——英文按 `[a-z0-9_]+` 分词，中文按二元组（bigram），无重叠不召回、同分按新近度排序；接口保持 `MemoryStore` 协议，方便以后替换为向量检索。
- **验证**：`test_retrieve_ranks_by_term_overlap_and_filters_unrelated`、`test_retrieve_supports_chinese_bigrams`、`test_retrieve_respects_user_isolation_and_limit`、`test_remember_tool_saves_memory_used_in_later_turn`。

## 6. Context 只有条数裁剪，没有压缩

- **现象**：旧 `ContextBuilder` 只按 `max_messages` 保留最近若干 turn，没有 token 预算、没有压缩、没有工具结果截断，也无法插入 memory。
- **处理**：重写为「turn 分组 → 条数 + token 双预算保留最近完整 turn（最新 turn 必保）→ 更早 turn 生成规则摘要（每条一行 User/Assistant/Tools）→ 超长 tool 结果截断 → memory 块插入 → 剥离 reasoning」，并返回 `BuiltContext(messages, stats)` 供 trace 记录。摘要不调用 LLM：确定性、零额外费用、测试不需要 API Key；`_summarize_turns` 是后续替换 LLM 摘要的唯一入口。
- **验证**：`tests/test_context.py` 全部用例（预算、摘要、截断、memory 块位置、reasoning 剥离、摘要长度上限）。

## 7. 摘要预算很小时，最新旧 turn 被整行丢弃

- **现象**：测试 `summary_max_chars=200` 时，header 已占 103 字符，单行摘要约 250 字符，超预算后一行都放不下，摘要只剩 `- ...`，旧信息全部丢失。
- **处理**：单行超预算且尚未保留任何行时，截断该行到剩余预算并加 `...` 保留；同时避免截断后又插入 `- ...` 导致总长超出上限（曾出现 204 > 200）。
- **验证**：`test_summary_is_capped_by_summary_max_chars`。

## 8. `todo` 是进程内全局状态，不随 Session 隔离

- **现象**：旧 `create_default_registry` 用闭包里的 `todo_items` 列表，所有 session 共享，进程重启丢失。
- **处理**：新增 `TodoStore`：有数据库路径时用 SQLite `todos(session_id, content, created_at)` 持久化，否则退回进程内 dict（便于单测）；`todo` 工具声明 `needs_context=True`，通过 `ToolContext.session_id` 取当前会话。
- **验证**：`test_todo_is_isolated_per_session`、`test_todo_persists_across_registry_instances`、`test_multiple_tool_rounds`。

## 9. Trace 只写日志，无法按 session / trace 查询

- **现象**：`LoggingTrace` 只调用 `logger.info`，事件字段零散，无法回答「这轮请求调了哪些工具、耗时多少」。
- **处理**：新增 `SQLiteTraceStore`（`trace_events` 表，`trace_id`/`session_id` 成列、其余字段 JSON）与 `CompositeTrace` 同时写日志和 SQLite；Runtime 每轮生成 `trace_id`，发射 `agent.started`、`memory.retrieved`、`context.built`、`llm.requested`、`llm.completed`、`llm.failed`、`tool.started`、`tool.completed`、`tool.failed`、`agent.max_tool_rounds`、`agent.completed`、`agent.failed`；`ChatResponse` 返回 `trace_id`，新增 `GET /sessions/{session_id}/traces`。
- **验证**：`test_runtime_writes_trace_events`、`test_llm_failure_is_traced`、`test_sqlite_trace_store_persists_and_filters`、`test_api_exposes_trace_events`。

## 10. 旧库 Schema 没有 `user_id` / `updated_at`

- **现象**：`sessions` 表旧结构只有 `id, created_at`，`CREATE TABLE IF NOT EXISTS` 不会补列，升级后读写会报错。
- **处理**：`_initialize` 里检查 `PRAGMA table_info(sessions)`，缺列时 `ALTER TABLE ADD COLUMN` 并回填 `updated_at = created_at`。
- **验证**：代码审查 + `test_session_store.py` 全量用例。

## 11. `ToolError` 基类缺失导致导入失败

- **现象**：Runtime 改为捕获 `ToolError`，但 `registry.py` 只定义了 `ToolExecutionError` 及其子类，pytest 收集阶段直接 `ImportError`。
- **处理**：补全异常层级：`ToolError` 为基类，`ToolExecutionError(ToolError)`，`ToolNotFoundError` / `ToolArgumentError` / `ToolTimeoutError` 继承 `ToolExecutionError`。这样既兼容旧代码对 `ToolExecutionError` 的捕获，也能在 Runtime 里统一捕获所有工具错误。
- **验证**：`pytest` 收集通过；`test_tools.py` 中分别断言子类异常。

## 12. 重试测试里 Fake HTTP Client 每次新建导致响应被重复消费

- **现象**：重试测试中 `httpx.Client` 每次重试都会被重新构造，`FakeHTTPClient` 构造时 `list(responses)` 拷贝了一份完整列表，于是每次重试都拿到第一个失败响应，永远无法成功；同时 `calls` 记录也只留在最后一个实例上。
- **处理**：测试替身改为共享同一个 `responses` 列表和同一个 `calls` 列表（由 `install_fake_http` 创建并传给每个 client 实例）。
- **验证**：`test_client_retries_retryable_status_then_succeeds`、`test_client_gives_up_after_retries`、`test_client_retries_transport_errors`。

## 13. 工具超时不能用 `signal.alarm`

- **现象**：常见做法是 `signal.alarm` 实现超时，但 Windows 不支持 `SIGALRM`，且 FastAPI 同步端点运行在线程池里，signal 只能在主线程使用。
- **处理**：`ToolRegistry._call_with_timeout` 用 daemon 线程执行 handler + `join(timeout)`，超时抛 `ToolTimeoutError`；注释与 README 写明「只能停止等待，无法强杀 Python 线程」。
- **验证**：`test_registry_enforces_timeout`。

## 14. 工具参数校验太浅

- **现象**：旧 `_validate` 只检查 required、未知参数、顶层类型和 enum，不检查嵌套对象、数组元素、数值范围、字符串长度，`additionalProperties` 也未真正参考 schema。
- **处理**：改为递归校验，支持 type（含类型列表）、enum、minimum/maximum、minLength/maxLength、required、properties、additionalProperties、items/minItems/maxItems；错误路径带层级（如 `payload.tags[0]`）。不引入 `jsonschema` 依赖，保持最小依赖面。
- **验证**：`test_registry_validates_required_and_types`、`test_registry_validates_enum_and_min_length`、`test_registry_validates_nested_objects_and_arrays`。

## 15. 思考：为什么保留骨架而不是推翻重写

- 现有分层（`agent` / `llm` / `tools` / `observability` / `core`）与题目考察点一一对应；URL 校验、密钥脱敏、CI 配置和测试基线是可复用的存量；README 中 ACC 复用声明也是面试可解释的素材。
- 骨架的问题是实现完成度，不是结构错误。因此保留目录与依赖方向，重写/扩展内部实现（约 70% 代码量变化），并通过 83 个测试验证行为。

## 16. 审批挂起时 Session 状态怎么存

- **问题**：工具执行到一半需要人工审批，进程不能阻塞等待（同步 HTTP 会占线程直到超时），只能把这一轮挂起，等审批决定后从断点继续。需要保存「回到哪里继续」的全部信息。
- **处理**：在 `sessions` 表加 `pending_state`（JSON）：`trace_id`、`round_index`（当前是第几个 loop round）、`tool_rounds`（已计入的工具轮数）、`user_text`（恢复时重新召回 memory 用）、`approval_id`（当前等待的审批单）、`remaining_calls`（从被挂起调用开始的所有未处理 `tool_calls` 的序列化）。恢复时先补齐 `remaining_calls`，清空 `pending_state`，再从 `round_index + 1` 继续 loop，`tool_rounds` 沿用原值。
- **验证**：`test_run_pauses_for_approval_then_resume_executes`、`test_two_gated_calls_in_one_round_pause_twice`。

## 17. 挂起时已写入的 assistant tool_calls 缺少 tool 结果

- **问题**：挂起前 `assistant(tool_calls=[fs_write])` 已经落库，但对应的 `tool` 消息还没写。如果此时模型再被调用（或用户发新消息），OpenAI 协议会因缺少 `tool_call_id` 的响应而报错；如果直接丢弃 assistant 消息，历史又和已执行的 tool 结果对不上。
- **处理**：挂起期间 `run()` 直接拒绝新消息（`PendingApprovalError` → 409），模型不会看到不完整的交换；`resume` 无论批准还是拒绝都先把这条调用的 `tool` 消息补齐（拒绝时写 `{"error": "Tool call rejected by approver: ..."}`），然后才重建上下文继续 loop。
- **验证**：`test_new_message_is_rejected_while_waiting_for_approval`、`test_rejected_approval_turns_into_tool_error_and_continues`、`test_low_risk_calls_before_gated_call_run_before_pausing`。

## 18. 审批消费与工具结果写入之间的崩溃窗口

- **问题**：`ApprovalStore.consume` 把审批改成 `consumed` 之后、执行工具并写入 `tool` 消息之前，如果进程崩溃，`pending_state` 仍指向一个已消费的审批单。若允许重放，可能重复执行有副作用的工具。
- **处理**：不做跨表事务（两个 store 各自连接 SQLite，强行合并会打乱分层）。`resume` 遇到 `consumed` 的审批直接返回 409「already consumed」，宁可让人工检查也不自动重放；README 的 Known limitations 明确写出这个边界。正常路径下 `resume` 完成会清空 `pending_state`，重复调用得到 `NoPendingApprovalError`。
- **验证**：`test_resume_after_completion_has_nothing_to_do`、`test_approvals.py` 的 CAS 用例。

## 19. 过期审批的 consume 报错信息不准确

- **问题**：测试 `test_expired_approval_cannot_be_decided_or_consumed` 失败——一个已过期的 `pending` 审批调用 `consume` 时，兜底判断先看状态再看过期，报的是 `Approval is still pending` 而不是 `expired`。
- **处理**：调整 `consume` 兜底顺序：`rejected` / `consumed` 优先，其次检查 `expires_at <= now` 报过期，最后才是 `pending`（未过期的 pending 才是 still pending）。
- **验证**：`test_expired_approval_cannot_be_decided_or_consumed` 通过。

## 20. 为什么审批要绑定动作指纹并在 resume 时重新校验

- **问题**：审批如果只绑定工具名，批准「写 notes.txt」就可能被拿去执行另一份参数；`pending_state` 存在数据库里，理论上可能被改写。
- **处理**：审批单记录 `sha256(tool_name + "\n" + canonical_json(arguments))`（键排序、紧凑分隔符，参数顺序无关）；`resume` 时对 `remaining_calls[0]` 重新计算指纹，并与审批单的 `tool_name`、`tool_call_id`、`arguments_fingerprint` 逐项比对，不匹配直接 409 且不执行工具。
- **验证**：`test_tampered_pending_arguments_fail_fingerprint_check`、`test_fingerprint_is_stable_and_argument_order_independent`。

## 21. 工作区围栏：防 `../` 与 symlink 逃逸

- **问题**：文件工具的路径来自模型输出，必须假设它可能是恶意的；简单字符串前缀检查挡不住 `sub/../../etc` 或指向外部的符号链接。
- **处理**：`Workspace.resolve` 先拒绝空路径和绝对路径，再对 `root / candidate` 做 `Path.resolve()`（会跟随 symlink、折叠 `..`），最后用 `is_relative_to(root)` 判断是否仍在根内；`fs_read` 还限制 64 KB、只接受 UTF-8，`fs_write` 标记 `requires_approval=True` 走人工审批。
- **验证**：`test_path_traversal_is_blocked`、`test_absolute_paths_are_rejected`、`test_symlink_escape_is_blocked`（Windows 无权限时自动跳过）、`test_oversized_file_read_is_rejected`、`test_non_utf8_file_read_is_rejected`。

