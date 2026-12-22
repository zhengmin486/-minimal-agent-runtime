# 架构设计：Agent 幂等性与重试（含异步执行边界）

> 本文主答笔试题 Part 2 第 4 题（Agent 幂等性与重试）。
> 第 3 题（后端与 Agent 的异步 / 同步机制）作为第 4 题的前置边界放在 §4：Agent 的一次执行本身就是"长耗时 + 有副作用 + 会失败"的任务，先决定"何时返回"（异步化），才谈得上"返回前后出了问题怎么办"（幂等与重试）；两者共用同一套任务状态机与同一张任务表，拆开设计会得到两套互相冲突的状态。
>
> 文中所有"现状"结论均对应本仓库当前代码（`app/` 目录），并给出文件与行号，便于逐条核对。

---

## 1. 现状与问题量化

### 1.1 当前执行链路

`POST /sessions/{session_id}/messages` 是完全同步阻塞的：

```
HTTP 请求 → send_message() → runtime.run() → [循环: LLM 调用 → 工具执行]* → 返回 ChatResponse
```

`app/main.py:187` 的 `send_message` 是一个普通 `def`（非 `async def`），FastAPI 会把它放进线程池执行；`runtime.run()` 在这个线程里一直跑到结束才返回。

### 1.2 最坏阻塞时间

参数取默认值（`app/core/config.py:55-62`）：

| 项 | 值 | 来源 |
|---|---|---|
| 单轮最大模型调用 | `MAX_TOOL_ROUNDS + 1 = 6` 次 | `runtime.py:436` `range(start_round, max_tool_rounds + 1)` |
| 触顶后的收尾调用 | +1 次 | `runtime.py:624` `_stop_at_limit` 再调一次 `llm.complete(tools=[])` |
| 单次调用尝试次数 | `LLM_MAX_RETRIES + 1 = 3` 次 | `openai_compatible.py:195` |
| 单次尝试超时 | `LLM_TIMEOUT = 45s` | `openai_compatible.py:200` |

最坏情况：7 次模型调用 × 3 次尝试 × 45s ≈ **945 秒（约 16 分钟）**，再加上工具执行时间与退避 `time.sleep`。这已经远超常见网关超时（30s / 60s），意味着：**一次正常的慢任务，在客户端看来就是超时；而超时之后会发生下面 1.3 的重复执行。**

### 1.3 三个具体缺陷

**缺陷 A：没有幂等键，客户端重试 = 重复执行。**
`ChatRequest` 只有 `message` 字段（`main.py:42-43`），请求体里没有任何可用于去重的标识。客户端超时重发同一条消息，会再走一遍完整链路：用户消息被持久化两次、模型被多调用一轮（多花钱）、写类工具（如 `fs_write`）可能产生第二次副作用。

**缺陷 B：同一 session 并发请求会互相破坏。**
`run()` 只检查了 `pending_state`（`runtime.py:144`），没有阻止两个并发的普通请求。而失败回滚用的是"按消息 id 删尾巴"：

```python
# runtime.py:181
self.sessions.delete_messages_from(session_id, first_message_id)
# session_store.py:227  →  DELETE FROM messages WHERE session_id = ? AND id >= ?
```

若 A、B 两个请求并发写同一 session，A 先写入 id=10，B 写入 id=11，随后 A 失败回滚，会把 B 的用户消息一并删掉（`id >= 10`）。这是"回滚范围按时间而非按归属界定"导致的越界删除。

**缺陷 C：LLM 层重试语义不完整。**

```python
# openai_compatible.py:16
_RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}
# openai_compatible.py:234
time.sleep(self.backoff_seconds * (2**attempt))
```

- 退避是**确定性**的（无抖动），多个 worker 同时遇到 429 会同步重试，形成惊群；
- 不解析 `Retry-After`，429 场景下按本地指数退避可能比服务端要求更早重试；
- 对 `POST /chat/completions` 重试且不携带幂等键，在"服务端已处理但响应丢失"的情况下存在重复计费的可能；
- 409 被列入可重试集合值得商榷（见 §6.1）。

### 1.4 已经做对、应当保留的部分

| 现有机制 | 位置 | 为什么值得保留 |
|---|---|---|
| 审批 `decide` 的 CAS | `approvals.py:222-231` | `WHERE id=? AND status='pending' AND expires_at > ?`，一次审批只能被决定一次 |
| 审批 `consume` 的 CAS | `approvals.py:246-252` | `approved → consumed` 只能成功一次，两个并发 resume 不可能都执行工具 |
| 动作指纹绑定 | `approvals.py:67-75` | `sha256(tool_name + canonical_json(args))`，批准一次写入不可能授权另一次写入 |
| 整轮失败回滚 | `runtime.py:177-192` | 失败不留半截对话 |
| 工具失败不致命 | `runtime.py:544-547` | 工具错误变成 `tool` 消息交回模型，循环继续 |
| `trace_id` 贯穿全轮 | `runtime.py:150` | 可观测性基础，任务化后可直接复用为 `run_id` 关联键 |

审批的 `consume` 本质上就是一个**至多一次（at-most-once）的副作用闸门**，这是第 4 题的核心构件，已经有了。

### 1.5 已知裂缝

README 的 Known limitations 已经承认：`consume` 审批与写入 `tool` 消息是两条独立语句（`runtime.py:263` 与 `runtime.py:279`），进程在两者之间崩溃，会留下"审批已消费 + session 仍处于 pending"的死状态，`resume` 返回 409 且不重放。这不是 bug，而是 at-most-once 策略的必然代价——本文 §5 给出把它升级为"至少一次 + 幂等执行"的具体方案。

---

## 2. 目标与非目标

**目标**

1. 任意耗时的 Agent 执行都不占用 HTTP 连接，也不因网关超时而失败。
2. 同一请求重复投递（客户端重试、网络重发、队列重复消费）**不会**产生重复的模型调用与重复的工具副作用。
3. 进程崩溃、worker 被杀、部署滚动升级后，任务不丢、不卡死、可恢复。
4. 失败可按错误类型自动重试，重试次数有上限，毒任务有出口（死信）。
5. 同一 session 的执行串行化，不同 session 之间并行。

**非目标**

- 不追求分布式意义上的 exactly-once。工程上可达的是 **at-least-once 投递 + 幂等执行 = 效果上的一次（effectively-once）**，本文所有设计以此为前提，不做虚假承诺。
- 不替换现有的 LLM 适配器与工具注册表，只在其外层增加任务与幂等边界。
- 现阶段不引入向量检索、流式推理等无关改造。

---

## 3. 总体架构

```
                    ┌──────────────┐
   客户端 ──POST──▶ │  API (无状态) │  1. 幂等键校验/登记
                    │              │  2. 写入 runs(queued)
                    └──────┬───────┘  3. 202 + run_id
                           │ 入队
                    ┌──────▼───────┐
                    │  消息队列     │  (Redis Streams / RabbitMQ / Kafka)
                    └──────┬───────┘
                           │ 拉取
                    ┌──────▼───────┐
                    │ Worker (多副本)│  4. CAS 抢占任务 + 租约
                    │  AgentRuntime │  5. 执行 / 暂停 / 重试 / 落库
                    └──────┬───────┘
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
        状态存储       幂等/审批表     trace_events
      (runs/messages)  (approvals/    (现有)
                        tool_executions)
```

**关键切分**：API 层只做"登记 + 入队"，不做执行；执行全部下沉到 worker。API 因此可以随时重启、随时扩容；worker 的扩缩容只影响吞吐，不影响正确性。

---

## 4. 异步执行边界（第 3 题，作为第 4 题的前置）

### 4.1 四种交互模式对比

| 模式 | 客户端体验 | 服务端代价 | 适用场景 |
|---|---|---|---|
| **同步阻塞**（现状） | 一次请求拿到结果 | 长任务占满线程池，撞网关超时 | 耗时稳定 < 5s 的短任务 |
| **提交 + 轮询** | 先拿 `run_id`，再查状态 | 最低，契约最简单 | 默认对外契约；跨公网、弱网 |
| **SSE 流式** | 逐 token / 逐事件推送 | 需长连接与流式解析 | 聊天 UI，需要即时反馈 |
| **回调 Webhook** | 提交后不管，完成时回调 | 需签名、重试、去重 | 服务间集成，事件驱动 |

**选型建议**

- **默认契约用"提交 + 轮询"**：`POST` 立即返回 `202 Accepted` + `run_id` + `Location: /runs/{run_id}`；`GET /runs/{run_id}` 返回状态与结果。理由是它对网关、负载均衡、客户端网络的要求最低，且天然兼容幂等重放。
- **SSE 作为增强**：`GET /runs/{run_id}/events`（`text/event-stream`）复用同一套状态机，把 `trace` 事件实时推给前端。现状适配器是非流式的（`openai_compatible.py:237-256` 一次性 `response.json()`），启用 SSE 需要新增 `stream=True` 的增量解析，属于独立改造，不阻塞主链路。
- **回调作为可选项**：提交时带 `callback_url`，完成时 POST 带 HMAC 签名与 `run_id`，客户端用 `run_id` 去重。

### 4.2 API 契约

```
POST /sessions/{session_id}/messages
Headers: Idempotency-Key: <客户端生成的 UUID>
Body:    {"message": "..."}

→ 202 Accepted
  Location: /runs/{run_id}
  {"run_id": "...", "status": "queued", "poll_after_ms": 500}

POST /sessions/{session_id}/resume        # 审批决定后恢复同一轮执行，同样是长耗时操作
→ 202 Accepted
  Location: /runs/{run_id}
  {"run_id": "...", "status": "queued", "poll_after_ms": 500}

GET /runs/{run_id}
→ 200 {"run_id", "status", "attempt", "trace_id", "result"?, "error"?, "approval_id"?}
```

状态取值的对外语义：

| status | 含义 | 客户端动作 |
|---|---|---|
| `queued` | 已入队未执行 | 继续轮询 |
| `running` | 执行中 | 继续轮询 |
| `waiting_approval` | 停在审批门控 | 去 `POST /approvals/{id}/decision`，再 `POST /sessions/{id}/resume` |
| `succeeded` | 完成 | 读 `result` |
| `failed` | 失败且不再重试 | 读 `error`，可换新幂等键重发 |
| `dead` | 重试耗尽进死信 | 人工介入 |
| `canceled` | 已取消 | — |

### 4.3 阻塞点改造清单

| 现状 | 问题 | 改造 |
|---|---|---|
| `send_message` 为同步 `def`（`main.py:187`） | 占用线程池槽位直到执行结束 | 改为只登记任务并立即返回 |
| `runtime.run()` 内联执行 | 无法脱离请求生命周期 | 由 worker 调用，API 不再直接调用 |
| `time.sleep` 退避（`openai_compatible.py:234`） | 阻塞 worker 线程 | 任务级重试用 `next_attempt_at` 延迟入队，不 sleep；调用级重试保留短退避 |
| 工具超时用守护线程（README Known limitations） | 线程无法强杀，只停止等待 | 保留；副作用控制交给 §5 的幂等表，而非超时 |

### 4.4 背压与并发控制

- **worker 并发度**由队列消费者数决定，与 API 副本数解耦。
- **队列深度**是天然的背压信号：深度持续增长 → 扩容 worker；超过阈值 → API 直接 `503` 快速失败，避免无界堆积。
- **按 `user_id` 限流**，防止单用户打满全局配额（可与第 6 题滑动窗口限流衔接）。
- **落库与入队不是原子的**：先写 `runs` 再入队，若入队失败，任务会永远停在 `queued`。因此以 `runs` 表为唯一真相源：worker 既消费队列唤醒，也周期性扫描 `status='queued' AND COALESCE(next_attempt_at, created_at) <= now` 兜底补投——队列只负责"尽快唤醒"，丢了也不丢任务；若要求严格，可在同一事务里写 outbox 表再投递。
- **session 级串行**见 §6.3。

### 4.5 部署与运维

- API 与 worker 拆成两个 Deployment：API 无状态可随意扩缩；worker 按队列深度做 HPA。
- worker **优雅停机**：收到 SIGTERM 后停止领取新任务，等待当前 `run` 完成或让租约自然过期，避免任务卡在 `running`。
- 队列选型权衡：

| 方案 | 优势 | 代价 |
|---|---|---|
| Redis Streams | 起步最快，依赖最少 | 延迟重试需自行实现，消费确认语义较弱 |
| RabbitMQ | TTL + 死信交换机可实现延迟重试，运维轻 | 吞吐上限相对低 |
| RocketMQ | 原生延迟消息、事务消息 | 运维成本较高 |
| Kafka | 吞吐最高，offset 语义清晰 | 延迟重试与逐条 ack 需自建 |

建议：先用 Redis Streams 或 RabbitMQ 把状态机跑通，规模上来再迁移到 Kafka / RocketMQ——**状态机与幂等表都在数据库里，队列是可替换组件**。

---

## 5. 幂等设计（第 4 题）

### 5.1 幂等键的定义与作用域

- **来源**：客户端通过 `Idempotency-Key` 请求头传入（业界通行做法，IETF 有对应头部草案）；若未传，服务端生成并在响应中返回，但此时**不提供跨请求去重保证**。
- **作用域**：`(session_id, idempotency_key)` 唯一。不同 session 用同一个 key 互不影响。
- **请求指纹**：`request_fingerprint = sha256(session_id + "\n" + user_id + "\n" + message)`，用于识别"同 key 不同内容"的误用。
- **保留期**：`expires_at = now + 24h`。注意复用不是"到期自动失效"——`UNIQUE (session_id, idempotency_key)` 是**永久约束**，只要旧行还在，同 key 再 INSERT 就会 `ON CONFLICT DO NOTHING` 命中旧行、永远返回旧 run。要让 key 真正可复用，必须由归档任务把过期终态行搬走腾位（见 §5.3「归档与键复用」）。
- **复用语义（明确定义）**：`expires_at` 之前，key 恒定映射到同一个 run；到期**且该 run 已终态**、被归档之后，同 key 才可创建新 run。若到期但 run 仍未终态（`queued`/`running`/`waiting_approval`），**不归档、不复用**——不能把一个还在执行的任务"过期"掉，此时同 key 仍返回同一个 `run_id`。

**三种重复情况的处理**

| 情况 | 判定 | 响应 |
|---|---|---|
| 同 key + 同指纹，任务在途 | 命中已有 `run` | `202` + **同一个 `run_id`**（不新建任务） |
| 同 key + 同指纹，任务已完成 | 命中已有 `run` | `200` + 已存储的结果（结果重放，不重新执行） |
| 同 key + 不同指纹 | 指纹冲突 | `409 Conflict` |

这一步就消除了 §1.3 的缺陷 A：客户端重试只会拿到同一个 `run_id`。

### 5.2 任务状态机

```
              ┌────────────────── retry (attempt < max) ──────────────────┐
              │                                                            │
   POST ──▶ queued ──claim──▶ running ──▶ succeeded                        │
              │                 │                                          │
              │                 ├──▶ waiting_approval ──resume──▶ running  │
              │                 │                                          │
              │                 └──▶ failed ──▶ dead (attempt 用尽 → DLQ)   │
              │                         ▲──────────────────────────────────┘
              └──cancel──▶ canceled
```

- `claim` 是 CAS 抢占，不是"读出来再写回去"（见 §5.3）。
- `waiting_approval` 不算失败：它对应现有的审批暂停（`runtime.py:375-381`），任务记录保留，审批决定后由 `resume` 继续同一 `trace_id`。
- **审批超时**：审批单带 TTL（`APPROVAL_TTL_SECONDS`，`config.py:62`），过期后 `resume` 返回 409。若 run 一直停在 `waiting_approval`，会永久占住 `idx_runs_one_active` 的活跃槽，同一 session 再也发不了新任务。因此需要超时扫描：`waiting_approval` 且对应审批已过期 → 转 `failed`（`error_type=approval_expired`），释放活跃槽，允许用新幂等键重新发起。
- `dead` 是重试预算耗尽的出口，必须有人工处理路径（告警 + 死信查询接口）。

### 5.3 数据模型

```sql
CREATE TABLE runs (
    id                  TEXT PRIMARY KEY,          -- run_id (UUID)
    session_id          TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status              TEXT NOT NULL,             -- queued|running|waiting_approval|succeeded|failed|dead|canceled
    attempt             INTEGER NOT NULL DEFAULT 0,
    max_attempts        INTEGER NOT NULL DEFAULT 3,
    worker_id           TEXT,
    lease_expires_at    TEXT,                      -- 租约到期时间
    -- 可不写，由默认值兜底；写入路径见下方「登记」。
    -- 关键：任何回到 queued 的路径都必须让它非 NULL，否则抢占条件永远不成立。
    -- 格式必须与应用的 isoformat() 一致（T 分隔、带 +00:00），不能用 CURRENT_TIMESTAMP：
    -- 它产出 "2026-12-22 17:40:55"（空格分隔、无时区），与 "2026-12-22T17:00:00+00:00"
    -- 做字符串比较时 ' ' < 'T'，会让本该为 False 的比较变成 True，延迟重试提前生效。
    next_attempt_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    message             TEXT NOT NULL,
    result_json         TEXT,
    error_type          TEXT,
    error_message       TEXT,
    trace_id            TEXT NOT NULL,             -- 复用现有 trace 关联
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    expires_at          TEXT NOT NULL,             -- 幂等键保留期
    UNIQUE (session_id, idempotency_key)
);

CREATE INDEX idx_runs_queue   ON runs(status, next_attempt_at);
CREATE INDEX idx_runs_session ON runs(session_id, created_at);

-- 同一 session 同时只允许一个活跃任务（部分唯一索引，SQLite 与 PostgreSQL 均支持）
CREATE UNIQUE INDEX idx_runs_one_active ON runs(session_id)
    WHERE status IN ('queued', 'running', 'waiting_approval');
```

**登记（幂等入口）**

这里有两个不同的冲突，必须分别判别，不能只靠一条 `ON CONFLICT`。**而且不能靠捕获异常来判别**——实测 SQLite 对这两类冲突给出的报错文本与错误码完全一致（都是 `UNIQUE constraint failed: runs.session_id` / `SQLITE_CONSTRAINT_UNIQUE 2067`），拿异常信息区分是行不通的。必须显式 `SELECT` 判断先命中哪个约束：

```sql
BEGIN IMMEDIATE;                                  -- 写锁，串行化查重与插入

-- ① 幂等键冲突：同 (session_id, idempotency_key) 已存在 → 重放旧 run
SELECT id, status, request_fingerprint FROM runs
 WHERE session_id = ? AND idempotency_key = ?;
--   命中且 fingerprint 相同 → 200（终态）/ 202（在途）返回该 run
--   命中且 fingerprint 不同 → 409 fingerprint_mismatch
--   未命中 → 继续 ②

-- ② 活跃任务冲突：同 session 已有 queued/running/waiting_approval 的其它 run
SELECT id, status FROM runs
 WHERE session_id = ? AND status IN ('queued', 'running', 'waiting_approval');
--   命中 → ROLLBACK，返回 409 session_busy，body 带上活跃 run_id 供客户端轮询
--   未命中 → 继续插入

INSERT INTO runs (id, session_id, user_id, idempotency_key, request_fingerprint,
                  status, message, trace_id, created_at, updated_at, expires_at,
                  next_attempt_at)
VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?);
--  next_attempt_at 必须显式写 now：DEFAULT 只是兜底，写入路径不能依赖它

COMMIT;
```

两个唯一索引仍要保留——它们是并发的最后一道防线：若两个请求恰好都通过了 ①、② 的 `SELECT`（虽然 `BEGIN IMMEDIATE` 已经排除同进程外的并发），`INSERT` 会抛 `IntegrityError`，此时返回 `500` 并记为"不应发生"，因为它意味着 `SELECT` 与 `INSERT` 之间有并发穿透，是需要排查的异常而不是正常路径。

**为什么不用一条 `ON CONFLICT DO NOTHING`**：单条 upsert 只能告诉你"没插进去"，分不清是幂等键命中还是活跃任务冲突；而这两种情况的响应码与语义完全不同（前者重放旧 run，后者拒绝新任务）。SQLite 的冲突目标虽可带 `WHERE` 推断部分索引，仍无法区分冲突来源。`BEGIN IMMEDIATE` 把"查重 + 插入"放进同一个写事务，避免两个并发请求都查不到再同时插入。

`BEGIN IMMEDIATE` 与"先 SELECT 再 INSERT"的语义要分清：前者只保证写串行，不阻止别人在你 SELECT 之后写入。所以 ①、② 两条 `SELECT` 必须都在同一事务内，事务内不允许出现 `await` / LLM 调用等会让出执行权的操作。

**抢占（worker 领取任务，CAS + 租约）**

```sql
UPDATE runs
   SET status = 'running', worker_id = ?, lease_expires_at = ?, attempt = attempt + 1,
       updated_at = ?
 WHERE id = (SELECT id FROM runs
              WHERE status = 'queued'
                AND COALESCE(next_attempt_at, created_at) <= ?
              ORDER BY COALESCE(next_attempt_at, created_at) ASC LIMIT 1)
   AND status = 'queued';
-- rowcount == 1 才算抢到；两个 worker 并发只有一个成功
```

`COALESCE` 是防御性的：正常路径下 `next_attempt_at` 已由 `NOT NULL DEFAULT` 与显式写入保证非空，但历史数据或手工改库里若有 NULL，`NULL <= ?` 恒不成立，会让任务永远领不到。用 `COALESCE` 兜底成 `created_at`，等价于"立即可执行"。

**续租与回收**

- worker 执行期间按 `lease_expires_at - now` 的一半周期续租（`UPDATE ... WHERE id=? AND worker_id=?`）。
- 回收器扫描 `status='running' AND lease_expires_at < now`，把任务改回 `queued` **并重置 `next_attempt_at = now`**（`attempt` 已在抢占时自增）→ 崩溃的 worker 不会永久占住任务，也不会因为 `next_attempt_at` 仍指向旧时间而被反复立即重抢。
- 回收与续租之间用 CAS 分隔：回收语句带 `AND worker_id = ?` 或 `AND lease_expires_at < ?`，防止把刚续租成功的任务抢回去。

**归档与键复用（解决 §5.1 的永久 UNIQUE 问题）**

`UNIQUE (session_id, idempotency_key)` 是永久约束，靠"到期"不会让 key 可用。必须有一条归档任务：

```sql
-- 定期执行：把已终态且过保留期的行搬到 runs_archive（同结构）
BEGIN IMMEDIATE;                              -- 必须同事务：分两条自动提交会有并发重复搬运/丢行

INSERT INTO runs_archive SELECT * FROM runs
 WHERE status IN ('succeeded', 'failed', 'dead', 'canceled')
   AND expires_at < ?;                        -- 参数：now
-- 若 runs_archive 未建主键约束而出现重复归档，改 INSERT OR IGNORE 并靠主键去重

DELETE FROM runs
 WHERE status IN ('succeeded', 'failed', 'dead', 'canceled')
   AND expires_at < ?;                        -- 同一个 now

COMMIT;
```

`runs_archive` 与 `runs` 同结构，但不带 `UNIQUE (session_id, idempotency_key)` 与 `idx_runs_one_active`——归档的意义就是把这些约束释放掉。另外，归档之后同 key 重新建 run 会得到新 `run_id`，客户端若用旧 `run_id` 查结果应回落到 `runs_archive`，这条要在 API 契约里写明，否则会变成"过期后查不到"。`runs_archive` 上建 `(session_id, idempotency_key)` 普通索引以支持这次回落查询。

- 归档的前提是**终态**：`queued`/`running`/`waiting_approval` 即使 `expires_at` 已过也不动，否则会把正在执行的任务"过期"掉。
- 不做归档、也不改约束，就别在文档里写"过期后可复用"——那是假承诺。

### 5.4 分层重试策略

| 层 | 现状 | 目标策略 |
|---|---|---|
| **HTTP 客户端** | 无幂等键，重试即重复执行 | `Idempotency-Key` + 结果重放（§5.1） |
| **LLM 调用** | 3 次尝试，确定性指数退避，不看 `Retry-After` | 保留调用级重试；加**全抖动**退避；429/503 优先遵守 `Retry-After`；把 409 移出可重试集合（§6.1）；重试前记录 `attempt` 到 trace |
| **工具执行** | 不重试，失败变成 `tool` 消息交回模型 | **幂等工具**可重试；**非幂等工具**不自动重试，交给 §5.5 |
| **任务级** | 无 | 队列 + `next_attempt_at` 延迟重试 + `max_attempts` + 死信；重试预算（见下） |

**错误分类**

| 类别 | 示例 | 策略 |
|---|---|---|
| 可重试-瞬时 | 429、502/503/504、连接超时、传输错误 | 指数退避 + 全抖动，重试 |
| 可重试-冲突 | 队列不可用、数据库连接池耗尽 | 退避重试，但计入预算 |
| 不可重试-配置 | 缺 API Key、base URL 非法（`LLMConfigurationError`） | 立即 `failed`，不重试，告警 |
| 不可重试-请求 | session 不存在、参数校验失败 | 立即 `failed` |
| 正常终止 | `max_tool_rounds`、`waiting_approval` | **不是错误**，不进重试 |

**退避公式（全抖动）**

```
sleep = random(0, min(cap, base * 2 ** attempt))     # base=0.5s, cap=30s
```

确定性退避（现状）会让同时失败的 N 个 worker 在同一时刻重试，全抖动把它们打散。

**重试预算**：除单任务 `max_attempts` 外，加一个全局约束——重试流量不超过正常流量的 10%（滑动窗口计数）。否则在下游持续故障时，重试会放大故障，把"部分不可用"变成"完全不可用"。计数放共享存储（多 worker 用 Redis 滑动窗口，单机可直接统计 `runs` 表近 1 分钟 `attempt > 1` 的行数）；超预算时任务直接转 `dead`，不再排队。

**重试粒度：从检查点续跑，不从头重放**

任务级重试如果重新调用 `runtime.run()` 会从头重跑整轮：已完成的 LLM 轮次重复调用（重复计费），已成功的工具靠 `tool_executions` 吸收。现有 `sessions.pending_state`（`trace_id` / `round_index` / `tool_rounds` / `remaining_calls`）已经是天然的轮次级检查点：worker 重领任务时，若 session 存在 `pending_state` 则走 `resume()`，否则走 `run()`；`tool_executions` 再兜底保证同 `(run_id, tool_call_id)` 不重复产生副作用。这样重试只重做失败的那一轮，而不是整个任务。

### 5.5 工具副作用：把 at-most-once 升级为 at-least-once + 幂等执行

这是本文最关键的一节，直接回应 §1.5 的已知裂缝。

**问题**：`consume` 审批（`runtime.py:263`）与写入 `tool` 消息（`runtime.py:279`）是两条独立语句，中间崩溃 → 审批已消费、副作用可能已发生、对话里却没有记录，且 `resume` 返回 409 无法重放。

**方案：工具执行记录表（幂等表）**

```sql
CREATE TABLE tool_executions (
    run_id          TEXT NOT NULL,
    tool_call_id    TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,     -- 复用 fingerprint_action(tool_name, args)
    status          TEXT NOT NULL,     -- intent | done | failed
    result_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (run_id, tool_call_id)
);
```

**执行协议**

```
1. 意图登记：INSERT INTO tool_executions (run_id, tool_call_id, fingerprint, status='intent')
             ON CONFLICT DO NOTHING
2. 若已存在：
     2a. 先比对 fingerprint（= fingerprint_action(tool_name, args)）：
         不一致 → 参数已漂移，拒绝复用：409 / 记 failed，不能拿旧结果糊弄新参数
     2b. fingerprint 一致且 status='done' → 复用 result_json，不重新执行（幂等命中）
     2c. fingerprint 一致且 status='intent' → 上次执行结果未知，按工具类别处置（见下）
3. 若不存在 → 执行业务副作用
4. 提交事务（同一个连接、同一个事务内）：
     UPDATE tool_executions SET status='done', result_json=?
     INSERT INTO messages (session_id, payload, ...)        -- tool 消息
     UPDATE approvals SET status='consumed', consumed_at=?  -- 审批消费
5. 崩溃恢复：重启后扫描 status='intent' 的记录
     → 副作用可能已发生也可能未发生，取决于工具自身是否幂等
     → 幂等工具可直接重放；append 类工具靠存储层去重键吸收重复（见下）
```

**为什么必须比对指纹**：`(run_id, tool_call_id)` 是主键，但"同一次调用"这个假设本身可能被打破——例如重放时消息被编辑、模型重新生成 tool_call 复用了 id、或调试时手工触发。不复核参数就复用 `result_json`，等于把一次 `fs_write("a.txt")` 的结果拿去顶替 `fs_write("b.txt")`，静默产出错误状态。

**按工具性质分三类处理**

| 工具类型 | 例子 | 策略 |
|---|---|---|
| 天然幂等（读） | `calculator`、`search`、`fs_read` | 可安全重试 |
| 可幂等化（写） | `fs_write`、`todo`、`remember` | 写入时带 `(run_id, tool_call_id)` 作为去重键，重复写入被吸收 |
| 不可幂等（外部副作用） | 发消息、扣款、下单 | 不自动重试；保持审批 `consume` 的 at-most-once 闸门，崩溃后人工确认 |

**append 类工具不能只靠"带个键"，存储层必须真接住**：`todo`（`builtin.py:220-232`）与 `remember`（`builtin.py:297-305`）走的是 `INSERT`，天然不幂等，重放会多出一条。仅说"带去重键"是空话，得落到表结构与唯一索引上：

```sql
-- todos 加去重列，只在有 key 时生效（手工添加的仍可为 NULL）
ALTER TABLE todos ADD COLUMN origin_key TEXT;      -- '<run_id>:<tool_call_id>'
CREATE UNIQUE INDEX idx_todos_origin ON todos(session_id, origin_key)
    WHERE origin_key IS NOT NULL;

-- memories 同理（按 user_id 维度）
ALTER TABLE memories ADD COLUMN origin_key TEXT;
CREATE UNIQUE INDEX idx_memories_origin ON memories(user_id, origin_key)
    WHERE origin_key IS NOT NULL;
```

- 插入时 `INSERT ... ON CONFLICT(session_id, origin_key) DO NOTHING`，重复到 0 行即为已吸收，直接返回现有列表，不再产生第二条。
- `fs_write` 本身就是覆盖写，天然幂等，无需改动；`fs_read` 是读，无需去重键。
- `ToolContext`（`registry.py:32-37`）当前只有 `session_id`/`user_id`/`memory` 三个字段，需要新增 `run_id` 与 `tool_call_id` 才能把 `origin_key` 传下去——这一处改造 §7 之前漏列了。
- 环境变量/内存模式（`database_path is None`）下 `TodoStore` 走进程内 dict，没有唯一索引可依，去重需在 `add` 里自行判断 `origin_key` 是否已见；或明确声明该模式下不保证幂等。

**诚实的结论**：分布式环境下不存在真正的 exactly-once。可达的是"至少一次投递 + 幂等执行"，对读工具与可幂等化的写工具表现为"效果上的一次"；对不可幂等的外部副作用，只能选择 at-most-once（现状，宁可丢不可重）或 at-least-once（可能重复），这个取舍必须由业务显式决定，不能由框架默认。

**顺带修掉缺陷 B**：把"审批消费 + 工具消息写入 + 执行记录"放进**同一个数据库事务**（`BEGIN IMMEDIATE`），三者要么都成功要么都回滚。同时回滚范围从"按 `id >=` 删尾巴"改为"按 `run_id` 归属删除"（给 `messages` 加 `run_id` 列），彻底消除并发越界删除。

**但这个"同一事务"在当前代码上根本落不了地**——这句话必须写清楚，否则就是一个无法兑现的承诺。现状是每个存储类各开各的短连接：

| 类 | 打开连接的位置 |
|---|---|
| `ApprovalStore` | `approvals.py:94` |
| `SQLiteSessionStore` | `session_store.py:26` |
| `SQLiteMemoryStore` | `memory.py:119` |
| `SQLiteTraceStore` | `trace.py:58` |
| `TodoStore` | `builtin.py:181` |

`approvals.consume()` 自己 `with closing(connect())` 提交一次，`sessions.append_message()` 各自再开一次连接，两者不可能在同一个事务里。要落地必须加一个显式的数据库对象：

```python
# 新文件 app/core/db.py
class Database:
    """单连接（或连接池）+ 唯一的事务入口。"""
    def connect(self) -> sqlite3.Connection: ...          # 事务外：短连接，自动提交
    @contextmanager
    def transaction(self, conn: sqlite3.Connection | None = None):
        # 若已在事务中，加入现有事务（可重入，不新开连接）
        # 否则 BEGIN IMMEDIATE ... COMMIT / ROLLBACK
```

改造要点：

1. 五个存储类接受**可选的连接/事务参数**：`def consume(self, approval_id, *, conn=None)`，方法内部用 `conn or self._connect()`。这是唯一能让多条语句落在同一事务的方式。
2. `resume` 里的崩溃窗口（`runtime.py:263` 消费 → `:279` 写 tool 消息）改为一个 `with db.transaction() as conn:` 包住"消费审批 + 写执行记录 + 写 tool 消息 + 落 run 状态"四步；`append_message`、`consume`、`tool_executions.finish` 都传 `conn`。
3. 注意 `AgentRuntime` 现在是同步 `def`、单线程顺序执行（`runtime.py:_execute_tool_call`），事务内不要嵌套再加锁；`BEGIN IMMEDIATE` 会持有写锁，事务跨度应只覆盖这几条写语句，不要把 LLM 调用包进去。
4. 这属于 P2 改造，但**它比 `runs` 表更早被需要**：只要还在同一进程里跑，`PendingApproval` 的裂缝就存在；如果面试只问"你打算怎么修"，至少要能说出"共享连接 + 显式 transaction 上下文"这一层，而不是停在"放进同一个事务"这句话上。

---

## 6. 关键取舍与边界

### 6.1 为什么 409 不该自动重试

`openai_compatible.py:16` 把 409 列入可重试集合。409 表示冲突，重试通常不会改变结果，反而可能加剧冲突（例如并发写同一资源）。建议移出；真正的瞬时冲突由任务级重试 + 退避处理，且计入预算。

### 6.2 为什么不直接用消息队列做幂等

队列的 at-least-once 投递语义意味着**重复消费是常态**，因此幂等必须落在持久化状态里，而不能依赖队列的"恰好一次"承诺（Kafka 的事务也不能覆盖数据库与外部系统之间的边界）。`runs` 表的唯一索引是幂等的唯一真相来源，队列只负责投递。

### 6.3 session 级串行：为什么用部分唯一索引

- 现状只靠 `pending_state` 拦截（`runtime.py:144`），两个并发普通请求完全不受约束。
- 用 `idx_runs_one_active` 部分唯一索引，由数据库保证"同一 session 同时只有一个活跃任务"，不依赖应用层检查的时序，天然免疫并发。
- 代价：同一 session 的第二条消息会被拒绝或排队（返回 `409` 并提示前一个任务仍在执行），这是**期望行为**——对话本身是串行的语义。
- **必须显式判别，但不能靠捕获异常判别**：同 session 已有活跃任务时，`INSERT` 会撞 `idx_runs_one_active` 抛 `IntegrityError`。不能指望 `ON CONFLICT (session_id, idempotency_key) DO NOTHING` 顺手把这种情况也吸收掉——它只认幂等键那一条唯一约束。更麻烦的是：**SQLite 对"幂等键冲突"和"活跃任务冲突"给出的报错文本与错误码完全相同**（都是 `UNIQUE constraint failed: runs.session_id`，错误码都是 `2067`），想按约束名 catch 再分别转码是做不到的；PostgreSQL 没这个问题（`constraint` 字段会给出 `idx_runs_one_active`）。所以 SQLite 下必须在 `BEGIN IMMEDIATE` 事务里**先 `SELECT` 活跃 run 再 `INSERT`**，用查询结果判别走 `409 session_busy` 还是 `409 fingerprint_mismatch`（见 §5.3 登记段）。索引仍然保留，作用是在并发穿透时抛异常报警，而不是当正常分支来用。

### 6.4 SQLite 的边界

README 已指出"每次操作开短连接，不适合高写入并发"。本设计在单进程 / 低并发下可直接用 SQLite（`BEGIN IMMEDIATE` 提供写串行化）。多副本 worker 场景应迁移到 PostgreSQL：DDL 几乎不变（部分唯一索引、`ON CONFLICT` 都支持），换掉的是连接管理与锁实现。**建议在文档里明确"SQLite 是练习选型，不是生产选型"**，这比含糊其辞更经得起追问。

### 6.5 可观测性

复用现有 `trace_events`（`observability/trace.py`），新增字段与指标：

- 每个事件带 `run_id`、`attempt`、`worker_id`，与现有 `trace_id` 关联；
- 关键指标：队列深度、任务耗时分位值、重试率、幂等命中率（重复请求被拦截的次数）、死信数量、租约超时回收次数、审批等待时长（time-to-approval，从进入 `waiting_approval` 到决策的时间）；
- 幂等命中必须打点——它是"客户端在重试"的风向标，突增说明上游或网络有问题。

---

## 7. 与现有代码的映射

| 改动 | 涉及文件 | 说明 |
|---|---|---|
| **共享事务入口** | 新文件 `app/core/db.py`；改 `approvals.py:94`、`session_store.py:26`、`memory.py:119`、`trace.py:58`、`builtin.py:181` | 各存储类目前各开短连接，**事务边界落不了地**；改为接受可选 `conn`，方法内 `conn or self._connect()`，由 `Database.transaction()` 统一下发 |
| 新增 `runs` 表与状态机 | 新文件 `app/agent/runs.py` | 参照 `approvals.py` 的 CAS 写法；`next_attempt_at NOT NULL DEFAULT`，所有回 `queued` 的路径显式重置 |
| 新增 `tool_executions` 表 | 新文件 `app/agent/tool_executions.py` | 复用 `fingerprint_action`；**重放前比对 fingerprint** |
| append 类工具去重键 | `builtin.py:153-210`、`memory.py:124-137` | `todos`/`memories` 加 `origin_key` 列 + 部分唯一索引；`TodoStore.add`、`MemoryStore.save` 走 `ON CONFLICT DO NOTHING` |
| `ToolContext` 增字段 | `registry.py:32-37` | 增加 `run_id`、`tool_call_id`，否则去重键传不下去 |
| 幂等键归档任务 | 新文件 `app/worker.py` 或 `app/agent/archive.py` | 过期且终态的行搬到 `runs_archive`，否则同 key 永远命中旧 run |
| 两种冲突分判 | `main.py` 的 `send_message` | `BEGIN IMMEDIATE` 事务内先 `SELECT` 幂等键、再 `SELECT` 活跃 run、最后 `INSERT`；不可靠 catch 异常区分（SQLite 报错文本与码完全相同） |
| `messages` 增加 `run_id` | `session_store.py` | 回滚改为按归属删除；沿用现有 `_migrate` 增量迁移 |
| `send_message` 改为登记任务 | `main.py:186-203` | 返回 `202` + `run_id` |
| 新增 `GET /runs/{id}` | `main.py` | 状态查询 |
| worker 入口 | 新文件 `app/worker.py` | 拉取 → 抢占 → 落状态；回收器把 `running` 改回 `queued` 时重置 `next_attempt_at` |
| worker 重领分派 | `app/worker.py` + `runtime.py` | session 有 `pending_state` → `resume()`，否则 `run()`（从检查点续跑，见 §5.4） |
| 审批超时扫描 | 新 `app/agent/runs.py` | `waiting_approval` 且审批过期 → `failed(approval_expired)`，释放活跃槽 |
| 事务边界 | `approvals.py` + `session_store.py` + `runtime.py:263-279` | 消费审批、写工具消息、写执行记录放进同一事务；见 §5.5 |
| LLM 退避改造 | `openai_compatible.py:194-235` | 全抖动 + `Retry-After` + 移出 409 |
| 现有 `resume` 流程 | `runtime.py:194-303` | 复用，不改语义；触发方从 HTTP 变为 worker，接口返回 `202` + `run_id` |

**最小可行顺序**（每步都可独立验证）：

1. **P0 只做幂等**：加 `Idempotency-Key` + `runs` 表 + 唯一索引，执行仍然同步。收益最大、风险最低，立刻消除重复执行。**注意**：`next_attempt_at` 必须在 `INSERT` 里写值，否则 P1 接上 worker 的第一天，任务就全部领不到。
2. **P1 抽 worker**：`202` + 轮询、租约、崩溃回收（含重置 `next_attempt_at`）、审批超时扫描（`waiting_approval` 过期转 `failed` 释放活跃槽）。
3. **P2 事务与工具幂等表**：先抽 `Database.transaction()` + 给各存储类加 `conn` 参数，再改 `resume` 的 `runtime.py:263-279` 四步；同时修并发回滚越界。
4. **P3 增强**：SSE 流式、回调、按用户限流、迁移 PostgreSQL、归档任务自动化。

---

## 8. 面试追问预案

**Q：为什么不用消息队列的"恰好一次"语义？**
队列的 exactly-once 只覆盖队列自身，不覆盖"数据库写入 + 外部副作用"这个组合。幂等的真相必须落在持久化状态里（`runs` 唯一索引），队列只负责投递，可替换。

**Q：审批已经 CAS 消费了，为什么还要工具幂等表？**
CAS 消费保证"不会被执行两次"，但代价是崩溃后无法重放（at-most-once）。幂等表把语义升级为"至少一次 + 结果复用"：重复执行被吸收，崩溃可恢复。两者是不同层次的保障，可共存。

**Q：客户端不传幂等键怎么办？**
服务端生成并在响应返回，但明确不提供跨请求去重保证——这是契约上的诚实。同时对未带 key 的请求做限流，降低重复执行的影响面。

**Q：任务卡在 `running` 怎么办？**
租约 + 回收器：worker 崩溃后租约过期，回收器把任务改回 `queued`（重置 `next_attempt_at`）并让 `attempt` 已自增。这依赖"执行要么幂等、要么有幂等表兜底"，否则重放会产生重复副作用——所以 P0 的幂等必须先于 P1 的异步。

**Q：为什么 P0 先做幂等而不是先做异步？**
顺序反了会放大风险：异步化之后，重复投递会从"客户端手动重试"变成"队列常态重复消费"，如果那时还没有幂等，副作用会成倍增加。

**Q：SQLite 够用吗？**
单进程低并发够用；多副本 worker 应迁 PostgreSQL。DDL 基本不变，换的是连接与锁。文档里直接写明"SQLite 是练习选型"，比含糊其辞更可信。

**Q：为什么不用 Temporal 这类工作流引擎？**
Temporal 能直接提供重试、定时器、状态持久化，代价是引入独立服务与一套编程模型（workflow 必须确定性、副作用要拆成 activity）。对一个单体 Agent Runtime 的笔试题是过度设计；本设计的 `runs` 表 + CAS + 租约 + `tool_executions` 就是同一套思想的最小实现（状态落库、可重放、租约回收）。将来需要时可以把 `runs` 状态机迁到 Temporal，`AgentRuntime` 作为 activity 复用。

**Q：审批一直没人处理怎么办？**
审批单有 TTL，过期后 `resume` 返回 409；超时扫描把停在 `waiting_approval` 的 run 转 `failed(approval_expired)` 并释放 session 活跃槽，用户可用新幂等键重新发起。

---

## 9. 一句话总结

把 Agent 的一次执行从"HTTP 请求生命周期内的一段同步代码"，改造成"一条有状态、可重放、可恢复的任务记录"：**API 只登记不执行，worker 凭租约执行，幂等靠数据库唯一索引与工具执行记录保证，重试靠分层退避加预算控制**。现状代码里的审批 CAS、动作指纹、整轮回滚和 trace_id 已经是这套体系的雏形，本文做的是把它们从"单进程内的局部机制"扩展为"跨进程、可崩溃恢复的完整边界"。
