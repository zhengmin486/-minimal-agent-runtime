# Minimal Agent Runtime

A small Agent Runtime implemented without an Agent orchestration framework.

Tool selection is delegated to an LLM; the loop, tool registry, session persistence, context policy, long-term memory and tracing are owned by this application. LangGraph, OpenHands, OpenClaw, PI and similar frameworks are not used.

## 提交材料（HR 可直接查看）

- [项目说明与运行方式（README）](README.md)：项目功能、技术方案、运行方法和测试情况。
- [第四题：Agent 幂等与重试机制](docs/第四题-Agent幂等与重试机制.md)：笔试题完整回答，包含设计思路、仓库实现和后续改进。
- [项目问题与解决方案](docs/项目问题与解决方案.md)：开发过程中遇到的问题、处理方式及验证结果。
- [AI 辅助开发记录](docs/AI辅助开发记录.md)：AI 工具使用过程、人工决策与审查记录。

## Scope

- Agent loop: user message -> model response -> tool execution -> model follow-up -> final answer.
- Tool registry with JSON Schema definitions, recursive argument validation, per-session context and optional timeouts.
- Workspace-fenced file tools (`fs_read`, `fs_write`) and a human-in-the-loop approval flow adapted from ACC: an approval-gated call pauses the turn (`waiting_approval`), the approval is bound to the action fingerprint, decided once (CAS), consumed once (CAS), then `resume` continues the same turn.
- Independent, resumable sessions backed by SQLite, with a `user_id` dimension.
- Context construction with message/token budgets, rule-based compression of older turns and truncation of oversized tool results.
- Long-term memory isolated per user, retrieved before every model call and injected as a delimited system block.
- OpenAI-compatible chat-completions adapter with URL safety checks, credential redaction, retries and tolerant tool-call parsing.
- Persisted tool-call trace with a query endpoint.
- Tests using a deterministic mock LLM; no API key is required to run the test suite.

## Quick start

Requires Python 3.11 or later.

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env   # then fill in LLM_API_KEY / LLM_MODEL / LLM_BASE_URL
uvicorn app.main:app --reload
```

The API listens on http://127.0.0.1:8000 by default. Interactive API docs are at `/docs`.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible base URL. Plain HTTP is only allowed for loopback hosts. |
| `LLM_API_KEY` | empty | API key. Never commit a real key; `.env` is git-ignored. |
| `LLM_MODEL` | `gpt-4o-mini` | Model identifier. |
| `DATABASE_PATH` | `data/agent.db` | SQLite file for sessions, messages, memories, todos and trace events. |
| `MAX_TOOL_ROUNDS` | `5` | Maximum tool-call rounds per user message. |
| `MAX_CONTEXT_MESSAGES` | `20` | Maximum history messages sent to the model. |
| `MAX_CONTEXT_TOKENS` | `3000` | Approximate token budget for the whole prompt. |
| `MEMORY_TOP_K` | `3` | Number of memory items retrieved per turn. |
| `LLM_MAX_RETRIES` | `2` | Retries for retryable provider errors (408/409/429/5xx, transport errors). |
| `LLM_TIMEOUT` | `45` | Per-request timeout in seconds. |
| `WORKSPACE_ROOT` | `data/workspace` | Root directory for `fs_read` / `fs_write`; tool paths cannot escape it. |
| `APPROVAL_TTL_SECONDS` | `600` | How long a pending approval stays decidable and consumable. |

## API

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Process health check. |
| `POST` | `/sessions` | Create a session. Optional body: `{"user_id": "alice"}`. |
| `GET` | `/sessions` | List sessions; optional `?user_id=` filter. |
| `GET` | `/sessions/{session_id}` | Inspect a session and its persisted messages. |
| `DELETE` | `/sessions/{session_id}` | Delete a session and its messages. |
| `POST` | `/sessions/{session_id}/messages` | Send `{"message": "..."}` and run the agent loop. Returns `reply`, `stop_reason`, `tool_rounds`, `trace_id`, and `approval_id` when paused. Returns 409 while the session is paused for approval. |
| `POST` | `/sessions/{session_id}/resume` | Continue a turn paused with `stop_reason="waiting_approval"` after the approval has been decided. |
| `GET` | `/sessions/{session_id}/approvals` | List approval records of a session (arguments, fingerprint, status, timestamps). |
| `POST` | `/approvals/{approval_id}/decision` | Decide a pending approval: `{"approved": true, "approver": "alice"}`. One-shot; 409 if already decided or expired. |
| `GET` | `/sessions/{session_id}/traces` | Trace events for a session; optional `?trace_id=` and `?limit=`. |
| `GET` | `/users/{user_id}/memories` | List long-term memories of a user. |
| `POST` | `/users/{user_id}/memories` | Store a memory manually: `{"content": "..."}`. |

## Project layout

```
app/
  main.py                    FastAPI wiring and HTTP endpoints
  core/config.py             Environment settings
  agent/
    models.py                ToolCall, AssistantTurn, RunResult
    runtime.py               Agent loop, tool dispatch, rollback, stop reasons
    context.py               Turn grouping, budget, compression, memory block
    session_store.py         SQLite sessions/messages persistence
    memory.py                MemoryStore protocol + SQLiteMemoryStore
    approvals.py             Approval store: action fingerprint, CAS decisions, TTL
  llm/
    base.py                  LLMClient protocol and error types
    openai_compatible.py     Chat-completions adapter and response parsing
  tools/
    registry.py              ToolDefinition, ToolRegistry, validation, timeout
    builtin.py               calculator, search, todo, remember, fs_read, fs_write
  observability/trace.py     TraceSink, LoggingTrace, SQLiteTraceStore
docs/
  第四题-Agent幂等与重试机制.md  笔试第四题：Agent 幂等与重试机制
  项目问题与解决方案.md          开发问题、处理方式与验证结果
  AI辅助开发记录.md              AI 使用过程与人工审查记录
tests/                       Pytest suite with a scripted fake LLM
```

## Design

### Agent Loop and tool calling

`AgentRuntime.run(session_id, user_text)` performs:

1. Load the session (missing session raises `SessionNotFoundError` before any model call) and generate a `trace_id`.
2. Persist the user message and remember its row id.
3. Recall long-term memories for the user (`memory.retrieve`).
4. Build the context with `ContextBuilder` (system prompt, memory block, compressed summary, recent turns).
5. Loop for at most `MAX_TOOL_ROUNDS + 1` model calls:
   - Call `llm.complete(messages, tools=self.tools.schemas())`.
   - No tool calls -> persist the assistant answer and return `stop_reason="completed"`.
   - Tool calls and the round limit is reached -> stop gracefully: emit `agent.max_tool_rounds`, ask the model for a final answer with `tools=[]` and a transient wrap-up instruction (not persisted), fall back to a fixed message if that call fails, and return `stop_reason="max_tool_rounds"`.
   - Otherwise persist the assistant tool-call message, execute every requested tool, persist one `role="tool"` message per call and continue.
6. If the model call raises `LLMRequestError`, the whole turn is rolled back: messages written since the user message (including assistant/tool records of earlier rounds in the same turn) are deleted with `delete_messages_from`, `agent.failed` is traced, and the error is re-raised. The API maps it to HTTP 502; the session stays consistent.

Tool failures never crash the loop. Unknown tools, schema violations, handler exceptions, timeouts and malformed model JSON arguments are converted into a tool message `{"error": "..."}` so the model can see the failure and retry. A malformed argument payload is carried as `ToolCall.argument_error` by the adapter and is not executed; the raw broken string is preserved on the stored assistant message.

Reasoning / thinking content (`reasoning_content` or `reasoning` from providers such as DeepSeek/Qwen) is parsed into `AssistantTurn.reasoning`, stored on the assistant message for inspection, and stripped by `ContextBuilder` before messages are sent back to the model.

### Tool registry

`ToolRegistry` stores `ToolDefinition(name, description, parameters, handler, needs_context, timeout_seconds)`. `schemas()` exposes OpenAI-style function schemas; the model decides which tool to call.

`execute(name, arguments, context)` validates arguments recursively against the subset of JSON Schema used by the built-in tools: `type` (including type lists), `enum`, `minimum`/`maximum`, `minLength`/`maxLength`, `required`, `properties`, `additionalProperties`, array `items`/`minItems`/`maxItems`. Errors use a small hierarchy rooted at `ToolError`: `ToolNotFoundError`, `ToolArgumentError`, `ToolTimeoutError`, `ToolExecutionError`.

Tools that need per-request data declare `needs_context=True` and receive a `ToolContext(session_id, user_id, memory)`. `todo` uses it to scope items to the session (SQLite-backed when a database path is configured); `remember` uses it to write long-term memory for the current user. `timeout_seconds` runs the handler in a daemon thread and returns `ToolTimeoutError` when the deadline passes (a Python thread cannot be killed; only waiting stops).

Built-in tools: `calculator` (AST-based arithmetic, no `eval`), `search` (deterministic local mock corpus), `todo` (per-session list), `remember` (registered only when a memory store is configured), plus the workspace tools below.

### Approval-gated tools and workspace fence (adapted from ACC)

Two workspace tools are registered when `WORKSPACE_ROOT` is set:

- `fs_read(path)`: reads UTF-8 text (up to 64 KB) from inside the workspace.
- `fs_write(path, content)`: writes a UTF-8 file, creating parent directories; `requires_approval=True`.

Both go through `Workspace.resolve`: absolute paths are rejected, the path is resolved (following symlinks) and rejected unless the final target stays inside the root, so neither `../` nor a symlink can escape.

`fs_write` is never executed directly. The flow mirrors ACC's action-fingerprint approval, trimmed to the single-agent case:

1. `run()` reaches an approval-gated call. Low-risk calls before it are already executed and stored; the gated call and everything after it stay pending.
2. `ApprovalStore.create` writes a `pending` approval with `expires_at = now + APPROVAL_TTL_SECONDS` and an **action fingerprint**: `sha256(tool_name + "\n" + canonical_json(arguments))` (sorted keys, compact separators). Approving one write can never authorize a different write.
3. `sessions.pending_state` stores `{trace_id, round_index, tool_rounds, user_text, approval_id, remaining_calls}`; the runtime returns `stop_reason="waiting_approval"` with `approval_id`. The paused session rejects new messages with 409.
4. `POST /approvals/{id}/decision` uses a conditional UPDATE (CAS): `status='pending' AND expires_at > now`. A second decision or an expired approval returns 409.
5. `POST /sessions/{id}/resume` checks the approval status and re-computes the fingerprint of the pending call (a tampered pending state fails with 409):
   - `approved`: `ApprovalStore.consume` does a CAS `approved -> consumed` (exactly one resume can execute the tool), the tool runs, its `tool` message is stored, then remaining calls are processed (a second gated call pauses again with a new approval) and the loop continues in the same `trace_id`.
   - `rejected`: no tool execution; a `tool` message `{"error": "Tool call rejected by approver: ..."}` is stored so the tool-call protocol stays valid and the model can react, then the loop continues.
   - `pending` / `consumed` / expired / fingerprint mismatch: 409.
6. When all pending calls are resolved, `pending_state` is cleared and the loop resumes at `round_index + 1` with the same `tool_rounds` counter.

Trace events: `approval.requested`, `approval.decided` (emitted by the API), `approval.consumed`, `tool.rejected`, `agent.resumed`; all share the turn's `trace_id`.

### Session storage and resume

SQLite tables:

- `sessions(id, user_id, created_at, updated_at)`
- `messages(id, session_id, payload, created_at)` with `payload` holding the OpenAI-format message JSON and a cascade delete on the session.

`append_message` returns the inserted row id and updates `sessions.updated_at`. `delete_messages_from(session_id, message_id)` rolls back the tail of a session. Existing databases created by the earlier scaffold are migrated with `PRAGMA table_info` + `ALTER TABLE` when `user_id`/`updated_at` are missing.

Because messages are persisted per session, a session can be resumed after a process restart simply by posting another message to the same `session_id`; the runtime reloads the persisted history before calling the model. Sessions with different ids (and users) never share messages.

### Memory

Long-term memory is separate from conversation history:

- **Write**: the model can call the `remember` tool (registered when `SQLiteMemoryStore` is configured) to store a durable fact or preference; `POST /users/{user_id}/memories` writes one manually. Records live in `memories(id, user_id, content, metadata, created_at)`.
- **Retrieve**: once per user turn, after the session context is assembled and before the first model call, `memory.retrieve(query=user_text, user_id=session.user_id, limit=MEMORY_TOP_K)`.
- **Ranking**: dependency-free term overlap. Latin text is tokenized into words, CJK runs into overlapping bigrams (SQLite's default tokenizers do not segment Chinese well). Memories sharing no term with the query are not returned; ties are broken by recency.
- **Placement**: retrieved items are inserted as a clearly delimited `role="system"` block right after the system prompt and before the compressed summary and conversation history:

```
<memory>
Relevant long-term memories retrieved for this user:
- [<id prefix>] <content>
</memory>
```

The user's own message is never modified. `EmptyMemoryStore` remains as an explicit placeholder when no backend is configured.

### Context management and compression

`ContextBuilder.build(system_prompt, history, memory_items)` never mutates persisted history. Policy, in order:

1. **Turn grouping**: history is split at each `user` message, so an assistant `tool_calls` message always stays together with its `tool` results.
2. **Budget**: keep turns from newest to oldest while the total history stays within `MAX_CONTEXT_MESSAGES` messages and `MAX_CONTEXT_TOKENS` approximate tokens (system prompt and memory block included). The newest turn is always kept verbatim, even if it alone exceeds the budget.
3. **Compression**: older turns that no longer fit are replaced by one rule-based summary line per turn (`User: ... | Assistant: ... | Tools: name(args); result: ...`), capped by `summary_max_chars` (newest old turns win; a single over-budget line is clipped rather than dropped). The summary is inserted as a `role="system"` message with a fixed header.
4. **Truncation**: `tool` messages inside the kept turns longer than `max_tool_content_chars` (default 1200) are cut and marked `... [truncated]`.
5. **Memory block**: inserted as described above.
6. **Reasoning stripping**: `reasoning` fields are removed from every message sent to the model.

Which messages are kept, trimmed or dropped:

| Message type | Persisted | Sent to model | When over budget |
|---|---|---|---|
| `system` prompt | no (config) | yes, first | never dropped |
| memory block | in `memories` | yes, after system prompt | capped by `MEMORY_TOP_K` |
| `user` / `assistant` text | yes | recent turns verbatim | older turns summarized |
| `assistant` `tool_calls` | yes | kept with its turn | older turns summarized |
| `tool` results | yes | kept with its turn | older turns summarized; oversized kept results truncated |
| `assistant.reasoning` | yes | **no** | stripped |
| compressed summary | no | yes, as `system` | regenerated per call |

Token counts are estimated by `estimate_tokens`: one token per CJK character plus one per four other characters, plus 4 tokens overhead per message. This avoids a tokenizer dependency; the budget is a soft limit, not an exact provider count. `BuiltContext.stats` records `message_count`, `history_count`, `dropped_messages`, `summarized_turns`, `truncated_messages`, `memory_items`, `token_estimate` and `compressed`, and the runtime traces them in `context.built`.

### Observability and trace

Every run emits events through a `TraceSink`. `CompositeTrace(LoggingTrace(), SQLiteTraceStore(db))` both logs and persists them to `trace_events(id, trace_id, session_id, event, payload, created_at)`. Events: `agent.started`, `memory.retrieved`, `context.built`, `llm.requested`, `llm.completed`, `llm.failed`, `tool.started`, `tool.completed`, `tool.failed`, `agent.max_tool_rounds`, `agent.completed`, `agent.failed`. Each event carries `trace_id` and `session_id`; the `trace_id` is returned by the chat endpoint and can be used with `GET /sessions/{session_id}/traces?trace_id=...`.

### Error handling summary

| Situation | Behaviour |
|---|---|
| Missing API key / bad base URL | `LLMConfigurationError` -> HTTP 503 |
| Provider HTTP 4xx (non-retryable) | `LLMRequestError` with `status_code` -> HTTP 502, no retry |
| Provider HTTP 408/409/429/5xx, transport error | retried up to `LLM_MAX_RETRIES` with exponential backoff, then `LLMRequestError` -> HTTP 502 |
| Malformed provider payload (no `choices`, bad `tool_calls`) | `LLMRequestError` -> HTTP 502 |
| Model returns unparsable tool arguments | not fatal: `argument_error` becomes a tool result, loop continues |
| Unknown tool / bad arguments / handler exception / timeout | tool message `{"error": ...}`, loop continues, `tool.failed` traced |
| Tool-round limit reached | graceful wrap-up, `stop_reason="max_tool_rounds"`, HTTP 200 |
| Approval-gated tool requested | `stop_reason="waiting_approval"` + `approval_id`, HTTP 200 |
| New message sent while session is paused for approval | `PendingApprovalError` -> HTTP 409 |
| Resume with nothing pending / approval still pending / expired / consumed / fingerprint mismatch | `NoPendingApprovalError` / `ApprovalStateError` -> HTTP 409 |
| Approval id not found | `ApprovalNotFoundError` -> HTTP 404 |
| Session missing | `SessionNotFoundError` -> HTTP 404 (nothing persisted) |
| Any failure after the user message is stored | turn rolled back, `agent.failed` traced, error re-raised |

### Relationship to Agent Command Center (ACC)

This runtime reuses selected, portable implementation patterns from the author's ACC standalone Agent runtime, while keeping the new project independent from ACC's application kernel.

- The provider URL validation and credential-redaction boundaries in `app/llm/openai_compatible.py` are extracted and adapted from ACC's `_normalize_endpoint` and `_redact` helpers.
- The approval flow in `app/agent/approvals.py` and `app/agent/runtime.py` ports ACC's approval kernel in a minimal form: action-fingerprint binding, one-shot CAS decisions, one-shot CAS consumption, TTL, `waiting_approval` pause and `resume`. ACC's mobile approval bridge, desktop task-level authorization and multi-agent takeover dispatch are intentionally not imported.
- The workspace fence in `app/tools/builtin.py::Workspace` follows ACC's workspace boundary rule: resolve the path, then reject anything outside the root (including symlink escapes).
- The tool registry and execution loop are exposed through new interfaces so they can be tested without ACC's database or CLI.
- ACC-specific database tables, CLI commands, multi-agent coordination, approval bridges, privileged coordination operations and workspace patch ledgers are intentionally not imported.

This is selective code reuse, not a claim that the ACC runtime was copied wholesale.

## Tests

```bash
pytest
```

The suite uses `tests/helpers.py::ScriptedLLM`, a deterministic fake model, so no API key or network access is required.

| File | Coverage |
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

## Development records

- [docs/ai-prompts.md](docs/ai-prompts.md): the AI prompts used during development and what was kept or changed after review.
- [docs/issues-and-solutions.md](docs/issues-and-solutions.md): problems found while building and how they were fixed.

## Known limitations

- Token counting is an estimate, not a provider tokenizer.
- Context compression is rule-based (deterministic, no extra LLM call); `_summarize_turns` is the single place to swap in an LLM summarizer.
- Memory retrieval is lexical (word + CJK bigram overlap), not embedding-based; `MemoryStore` is the boundary for a vector backend.
- Tool timeout stops waiting on a daemon thread; Python cannot forcibly terminate the handler.
- SQLite access opens a short-lived connection per operation; fine for this single-process exercise, not for high write concurrency.
- `:memory:` is only reliable for a single store instance; use a file path when running the full app.
- Approval consumption and writing the tool result are separate statements; if the process crashes between `consume` and storing the tool message, the session keeps a pending state pointing at a consumed approval and `resume` returns 409 instead of replaying a possibly side-effecting tool. Resolve by inspecting the session and starting a new turn.
