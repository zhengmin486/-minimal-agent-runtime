> [!WARNING]
> **历史失败稿（已废弃，非本次笔试答案）**
>
> 本文件仅用于保留早期方案与复盘记录。该版本曾将第 3 题「后端与 Agent 异步/同步机制」与第 4 题「Agent 幂等与重试机制」混合回答，存在范围偏移和设计过度扩张的问题。
>
> **请勿将本文作为最终答案评审。** 第 4 题正在重新独立设计，正式答案将在新的文档中提交。

# 架构设计：Agent 幂等性与重试（含异步执行边界）

> 第三题和第四题，在之前 AI Coding 的过程中都有一定的思考，同时在我的架构里，幂等和异步化用的是同一套状态机和任务表。所以干脆我都一起做了
> 下面所有「现状」都对着 `app/` 当前代码，标了文件和行号，可以逐条核。

---

## 1. 现状与问题

### 1.1 链路

`POST /sessions/{session_id}/messages` 全程同步阻塞：

```
HTTP 请求 → send_message() → runtime.run() → [LLM 判断 → 工具执行]* → 返回 ChatResponse
```

`app/main.py:187` 的 `send_message` 是普通 `def`，FastAPI 丢进线程池；`runtime.run()` 在这个线程里跑到结束才返回。

### 1.2 最坏要阻塞多久

按 `app/core/config.py:55-62` 的默认值算：

| 项 | 值 | 出处 |
|---|---|---|
| 主循环模型调用 | `MAX_TOOL_ROUNDS + 1 = 6` 次 | `runtime.py:436` `range(start_round, max_tool_rounds + 1)` |
| 触顶后收尾调用 | +1 次 | `runtime.py:624` `_stop_at_limit` 再调一次 `llm.complete(tools=[])` |
| 单次调用尝试 | `LLM_MAX_RETRIES + 1 = 3` 次 | `openai_compatible.py:195` |
| 单次尝试超时 | `LLM_TIMEOUT = 45s` | `openai_compatible.py:200` |

7 × 3 × 45 ≈ **945 秒，约 16 分钟**，还没算工具执行和退避。`30s / 60s` 的网关超时早就被穿了。慢任务在客户端就是超时；超时之后，就是下面三个缺陷。

### 1.3 三个缺陷

**A. 没有幂等键，重试就是重复执行。**
`ChatRequest` 只有 `message`（`main.py:42-43`），没有任何去重标识。客户端超时重发，整条链路再走一遍：user 消息存两次、模型多调一轮（多花钱）、`fs_write` 这类写工具可能再来一次副作用。

**B. 同 session 并发会互相删数据。**
`run()` 只看 `pending_state`（`runtime.py:144`），挡不住两个并发普通请求。而失败回滚是按消息 id 删尾巴：

```python
# runtime.py:181
self.sessions.delete_messages_from(session_id, first_message_id)
# session_store.py:227  →  DELETE FROM messages WHERE session_id = ? AND id >= ?
```

A、B 同时写同一 session：A 写进 id=10，B 写进 id=11，A 失败回滚，`id >= 10` 把 B 的消息一起删了。回滚范围按时间划，不按归属划，越界。

**C. LLM 重试语义不全。**

```python
# openai_compatible.py:16
_RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}
# openai_compatible.py:234
time.sleep(self.backoff_seconds * (2**attempt))
```

- 退避是确定性的，没有抖动。一堆 worker 同时撞 429，会同一时刻一起重试，惊群。
- 不看 `Retry-After`，429 可能比服务端要求的更早重试。
- `POST /chat/completions` 重试不带幂等键，「服务端已处理但响应丢了」时会重复计费。
- 409 进可重试集合不合适（§6.1）。

### 1.4 已经做对的，别推翻

| 机制 | 位置 | 为什么留 |
|---|---|---|
| 审批 `decide` 的 CAS | `approvals.py:222-231` | `WHERE id=? AND status='pending' AND expires_at > ?`，一次审批只能决定一次 |
| 审批 `consume` 的 CAS | `approvals.py:246-252` | `approved → consumed` 只能成功一次，并发 resume 不可能都执行工具 |
| 动作指纹 | `approvals.py:67-75` | `sha256(tool_name + canonical_json(args))`，批准一次写入授权不了另一次 |
| 整轮失败回滚 | `runtime.py:177-192` | 失败不留半截对话 |
| 工具失败不致命 | `runtime.py:544-547` | 工具错误变 `tool` 消息交回模型，循环继续 |
| `trace_id` 贯穿全轮 | `runtime.py:150` | 任务化后直接当 `run_id` 的关联键 |

`consume` 本质上已经是一个**至多一次（at-most-once）的副作用闸门**。幂等控制的核心构件，现成的。

### 1.5 已知裂缝

README 的 Known limitations 写了：`consume` 审批（`runtime.py:263`）和写 `tool` 消息（`runtime.py:279`）是两条独立语句，中间崩了，就留下「审批已消费 + session 还 pending」的死状态，`resume` 返回 409 且不重放。这不是 bug，是 at-most-once 的必然代价。§5.5 把它升级成「至少一次 + 幂等执行」。

---

## 2. 目标与非目标

**目标**

1. 再耗时的执行也不占 HTTP 连接，不因网关超时失败。
2. 同一请求重复投递（客户端重试、网络重发、队列重复消费）不产生重复的模型调用和工具副作用。
3. 进程崩、worker 被杀、滚动升级后，任务不丢、不卡死、能恢复。
4. 失败按类型自动重试，有上限，毒任务有出口（死信）。
5. 同一 session 串行，不同 session 并行。

**非目标**

- 不追分布式的 exactly-once。能落地的上限是 **at-least-once 投递 + 幂等执行 = 效果上的一次（effectively-once）**，全文以此为前提，不写假承诺。
- 不换 LLM 适配器和工具注册表，只在它们外面加任务与幂等边界。
- 不动向量检索、流式推理这些无关部分。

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
                    │ Worker (多副本)│  4. CAS 抢占 + 租约
                    │  AgentRuntime │  5. 执行 / 暂停 / 重试 / 落库
                    └──────┬───────┘
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
        状态存储       幂等/审批表     trace_events
      (runs/messages)  (approvals/    (现有)
                        tool_executions)
```

一刀切在 API 和执行之间：API 只登记 + 入队，不执行；执行全下沉到 worker。API 因此能随时重启扩容，worker 扩缩容只影响吞吐，不影响正确性。

---

## 4. 异步执行边界（幂等与重试的前置）

### 4.1 四种模式怎么选

| 模式 | 客户端 | 服务端代价 | 适用 |
|---|---|---|---|
| **同步阻塞**（现状） | 一次请求拿结果 | 长任务占满线程池，撞网关超时 | 稳定 < 5s 的短任务 |
| **提交 + 轮询** | 先拿 `run_id` 再查 | 最低，契约最简单 | 默认对外契约；跨公网、弱网 |
| **SSE 流式** | 逐 token / 逐事件推 | 长连接 + 流式解析 | 聊天 UI 要即时反馈 |
| **回调 Webhook** | 提交完不管 | 签名、重试、去重 | 服务间集成，事件驱动 |

- **默认用「提交 + 轮询」**：`POST` 立刻 `202 Accepted` + `run_id` + `Location: /runs/{run_id}`，`GET /runs/{run_id}` 查状态结果。对网关、LB、客户端网络要求最低，天然兼容幂等重放。
- **SSE 做增强**：`GET /runs/{run_id}/events`（`text/event-stream`）复用同一套状态机，把 trace 事件实时推前端。现状适配器是非流式的（`openai_compatible.py:237-256` 一次性 `response.json()`），要上 SSE 得新增 `stream=True` 增量解析，独立改造，不挡主链路。
- **回调做可选**：提交带 `callback_url`，完成时 POST 带 HMAC 签名和 `run_id`，客户端用 `run_id` 去重。

### 4.2 API 契约

```
POST /sessions/{session_id}/messages
Headers: Idempotency-Key: <客户端生成的 UUID>
Body:    {"message": "..."}

→ 202 Accepted
  Location: /runs/{run_id}
  {"run_id": "...", "status": "queued", "poll_after_ms": 500}

POST /sessions/{session_id}/resume        # 审批决定后恢复同一轮，同样是长耗时
→ 202 Accepted
  Location: /runs/{run_id}
  {"run_id": "...", "status": "queued", "poll_after_ms": 500}

GET /runs/{run_id}
→ 200 {"run_id", "status", "attempt", "trace_id", "result"?, "error"?, "approval_id"?}
```

| status | 含义 | 客户端 |
|---|---|---|
| `queued` | 已入队未执行 | 继续轮询 |
| `running` | 执行中 | 继续轮询 |
| `waiting_approval` | 停在审批门控 | `POST /approvals/{id}/decision`，再 `POST /sessions/{id}/resume` |
| `succeeded` | 完成 | 读 `result` |
| `failed` | 失败且不重试 | 读 `error`，可换新幂等键重发 |
| `dead` | 重试耗尽进死信 | 人工介入 |
| `canceled` | 已取消 | — |

### 4.3 阻塞点改造

| 现状 | 问题 | 改法 |
|---|---|---|
| `send_message` 同步 `def`（`main.py:187`） | 占线程池槽位直到结束 | 只登记任务，立刻返回 |
| `runtime.run()` 内联执行 | 脱离不了请求生命周期 | 由 worker 调用，API 不再直接调 |
| `time.sleep` 退避（`openai_compatible.py:234`） | 阻塞 worker 线程 | 任务级重试用 `next_attempt_at` 延迟入队，不 sleep；调用级保留短退避 |
| 工具超时用守护线程 | 线程杀不掉，只停止等待 | 保留；副作用控制交给 §5.5 的幂等表，不靠超时 |

### 4.4 背压与并发

- worker 并发度由队列消费者数定，和 API 副本数解耦。
- 队列深度就是背压信号：持续涨 → 扩 worker；超阈值 → API 直接 `503` 快失败，别无界堆积。
- 按 `user_id` 限流，防止单用户打满全局配额（可和第 6 题滑动窗口限流衔接）。
- **落库和入队不是原子的**：先写 `runs` 再入队，入队失败任务就永远卡 `queued`。所以以 `runs` 表为唯一真相源：worker 既消费队列唤醒，也定时扫 `status='queued' AND COALESCE(next_attempt_at, created_at) <= now` 兜底补投——队列只负责「尽快唤醒」，丢了也不丢任务；要严格就同事务写 outbox 再投。
- session 串行见 §6.3。

### 4.5 部署与运维

- API、worker 拆两个 Deployment：API 无状态随意扩缩；worker 按队列深度做 HPA。
- worker 优雅停机：收到 SIGTERM 停领新任务，等当前 run 完成或让租约自然过期，别卡在 `running`。
- 队列选型：

| 方案 | 优势 | 代价 |
|---|---|---|
| Redis Streams | 起步最快，依赖最少 | 延迟重试要自己实现，消费确认较弱 |
| RabbitMQ | TTL + 死信交换机可做延迟重试，运维轻 | 吞吐上限相对低 |
| RocketMQ | 原生延迟消息、事务消息 | 运维重 |
| Kafka | 吞吐最高，offset 语义清晰 | 延迟重试、逐条 ack 自建 |

先用 Redis Streams 或 RabbitMQ 把状态机跑通，规模上来再迁 Kafka / RocketMQ。**状态机和幂等表都在数据库里，队列是可替换组件。**

---

## 5. 幂等设计

### 5.1 幂等键

- **来源**：客户端传 `Idempotency-Key` 请求头；不传则服务端生成并在响应里返回，但此时**不保证跨请求去重**。
- **作用域**：`(session_id, idempotency_key)` 唯一，不同 session 用同一个 key 互不影响。
- **请求指纹**：`sha256(session_id + "\n" + user_id + "\n" + message)`，识别「同 key 不同内容」的误用。
- **复用语义**：`expires_at = now + 24h`，但 `UNIQUE (session_id, idempotency_key)` 是**永久约束**，到期不会自动失效。只有「到期 + run 已终态 + 被归档搬走」之后，同 key 才能建新 run。到期但还在 `queued`/`running`/`waiting_approval` 的，**不归档、不复用**，同 key 仍返回同一个 `run_id`——不能把正在跑的任务「过期」掉。归档见 §5.3。

| 重复情况 | 判定 | 响应 |
|---|---|---|
| 同 key + 同指纹，在途 | 命中已有 run | `202` + **同一个 `run_id`** |
| 同 key + 同指纹，已完成 | 命中已有 run | `200` + 存好的结果（重放，不重跑） |
| 同 key + 不同指纹 | 指纹冲突 | `409 Conflict` |

这样缺陷 A 就没了：客户端重试只拿同一个 `run_id`。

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

- `claim` 是 CAS 抢占，不是「读出来再写回去」（§5.3）。
- `waiting_approval` 不算失败：对应现有审批暂停（`runtime.py:375-381`），任务记录保留，决定后 `resume` 继续同一 `trace_id`。
- **审批超时**：审批单 TTL 由 `APPROVAL_TTL_SECONDS` 控制（`config.py:62`），过期后 `resume` 返 409。run 若一直停在 `waiting_approval`，会永久占着 `idx_runs_one_active` 的活跃槽，同 session 再也发不了新任务。所以要有超时扫描：`waiting_approval` 且审批过期 → 转 `failed`（`error_type=approval_expired`），放槽，允许换新幂等键重发。
- `dead` 是重试预算耗尽的出口，必须有人工路径（告警 + 死信查询）。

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
    lease_expires_at    TEXT,                      -- 租约到期
    -- 默认给「立即可执行」的时间；写入路径仍要显式写 now。
    -- 格式要能和应用的 isoformat() 直接比：T 分隔、带 +00:00。
    -- 这里 strftime 只到秒、无微秒，和带微秒的 isoformat() 不是逐字符同格式；
    -- 但 '+' (0x2B) < '.' (0x2E)，无微秒的值总小于同秒带微秒的值，
    -- 当「立即执行」兜底是安全的。真正写入统一用应用生成的 now，别混用。
    next_attempt_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),
    message             TEXT NOT NULL,
    result_json         TEXT,
    error_type          TEXT,
    error_message       TEXT,
    trace_id            TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    expires_at          TEXT NOT NULL,
    UNIQUE (session_id, idempotency_key)
);

CREATE INDEX idx_runs_queue   ON runs(status, next_attempt_at);
CREATE INDEX idx_runs_session ON runs(session_id, created_at);

-- 同一 session 同时只允许一个活跃任务
CREATE UNIQUE INDEX idx_runs_one_active ON runs(session_id)
    WHERE status IN ('queued', 'running', 'waiting_approval');
```

**登记（幂等入口）**

两个冲突要分开判，一条 `ON CONFLICT` 不够，而且**不能靠 catch 异常判**。

实测 SQLite 的行为：

| 冲突 | 报错文本 | 错误码 |
|---|---|---|
| 幂等键重复 `UNIQUE(session_id, idempotency_key)` | `UNIQUE constraint failed: runs.session_id, runs.idempotency_key` | 2067 `SQLITE_CONSTRAINT_UNIQUE` |
| 活跃任务冲突 `idx_runs_one_active` | `UNIQUE constraint failed: runs.session_id` | 2067 `SQLITE_CONSTRAINT_UNIQUE` |

错误码一样，文本虽然不同，但 SQLite 只列列名、不告诉你是哪条约束或索引，而且文本随表的唯一列组合变，靠解析字符串太脆（PostgreSQL 才有 `IntegrityError.diag.constraint_name` 直接给 `idx_runs_one_active`）。所以在 `BEGIN IMMEDIATE` 写事务里显式 `SELECT` 判：

```sql
BEGIN IMMEDIATE;                                  -- 写锁，串行化查重与插入

-- ① 幂等键冲突：同 (session_id, idempotency_key) 已存在 → 重放旧 run
SELECT id, status, request_fingerprint FROM runs
 WHERE session_id = ? AND idempotency_key = ?;
--   命中且指纹相同 → 200（终态）/ 202（在途）返回该 run
--   命中且指纹不同 → 409 fingerprint_mismatch
--   未命中 → 继续 ②

-- ② 活跃任务冲突：同 session 已有 queued/running/waiting_approval 的其它 run
SELECT id, status FROM runs
 WHERE session_id = ? AND status IN ('queued', 'running', 'waiting_approval');
--   命中 → ROLLBACK，返回 409 session_busy，body 带活跃 run_id 供客户端轮询
--   未命中 → 继续插入

INSERT INTO runs (id, session_id, user_id, idempotency_key, request_fingerprint,
                  status, message, trace_id, created_at, updated_at, expires_at,
                  next_attempt_at)
VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?);
--  next_attempt_at 显式写 now，DEFAULT 只兜底

COMMIT;
```

两条唯一索引仍保留，当并发最后一道防线：`BEGIN IMMEDIATE` 已经串行化写事务，正常不会穿透；真出现 `IntegrityError` 就返回 500 并记为异常，当 bug 查，不当正常分支。

**抢占（worker 领任务，CAS + 租约）**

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

`COALESCE` 是防御：正常路径 `next_attempt_at` 已由 `NOT NULL DEFAULT` + 显式写入保证非空，但历史数据或手工改库若有 NULL，`NULL <= ?` 恒假，任务永远领不到。兜底成 `created_at`，等价于立即可执行。

**续租与回收**

- worker 执行时按 `lease_expires_at - now` 的一半周期续租（`UPDATE ... WHERE id=? AND worker_id=?`）。
- 回收器扫 `status='running' AND lease_expires_at < now`，改回 `queued` **并重置 `next_attempt_at = now`**（`attempt` 抢占时已自增）。崩溃的 worker 不会永久占任务，也不会因为 `next_attempt_at` 停在旧时间被反复立即重抢。
- 回收和续租之间用 CAS 隔开：回收带 `AND worker_id = ?` 或 `AND lease_expires_at < ?`，防把刚续租的任务抢回去。

**归档与键复用**

`UNIQUE (session_id, idempotency_key)` 永久，光「到期」释放不了，必须归档搬走：

```sql
-- 定时：把已终态且过保留期的行搬到 runs_archive（同结构）
BEGIN IMMEDIATE;                              -- 同事务：拆两条自动提交会并发重复搬运/丢行

INSERT INTO runs_archive SELECT * FROM runs
 WHERE status IN ('succeeded', 'failed', 'dead', 'canceled')
   AND expires_at < ?;                        -- now
-- 若 runs_archive 无主键约束且可能重复归档，改 INSERT OR IGNORE 靠主键去重

DELETE FROM runs
 WHERE status IN ('succeeded', 'failed', 'dead', 'canceled')
   AND expires_at < ?;                        -- 同一个 now

COMMIT;
```

`runs_archive` 同结构，但不带 `UNIQUE (session_id, idempotency_key)` 和 `idx_runs_one_active`——归档的意义就是放掉这两个约束。归档后同 key 建新 run 会拿到新 `run_id`，客户端拿旧 `run_id` 查结果要回落到 `runs_archive`，这点要写进 API 契约，否则「过期后查不到」。`runs_archive` 上建 `(session_id, idempotency_key)` 普通索引支撑回落查询。

- 归档前提必须是终态：`queued`/`running`/`waiting_approval` 即使 `expires_at` 过了也不动。
- 不归档、不改约束，就别写「过期后可复用」——那是空话。

### 5.4 分层重试

| 层 | 现状 | 目标 |
|---|---|---|
| **HTTP 客户端** | 无幂等键，重试即重复 | `Idempotency-Key` + 结果重放（§5.1） |
| **LLM 调用** | 3 次尝试，确定性退避，不看 `Retry-After` | 保留调用级重试；加**全抖动**；429/503 优先遵守 `Retry-After`；409 移出可重试集合（§6.1）；重试前记 `attempt` 到 trace |
| **工具执行** | 不重试，错误变 `tool` 消息交回模型 | 幂等工具可重试；非幂等工具不自动重试，交 §5.5 |
| **任务级** | 无 | 队列 + `next_attempt_at` 延迟重试 + `max_attempts` + 死信；重试预算（下） |

**错误分类**

| 类别 | 例子 | 策略 |
|---|---|---|
| 可重试-瞬时 | 429、502/503/504、连接超时、传输错误 | 指数退避 + 全抖动，重试 |
| 可重试-冲突 | 队列不可用、连接池耗尽 | 退避重试，计入预算 |
| 不可重试-配置 | 缺 Key、base URL 非法（`LLMConfigurationError`） | 立即 `failed`，告警 |
| 不可重试-请求 | session 不存在、参数校验失败 | 立即 `failed` |
| 正常终止 | `max_tool_rounds`、`waiting_approval` | **不是错误**，不重试 |

**退避公式（全抖动）**

```
sleep = random(0, min(cap, base * 2 ** attempt))     # base=0.5s, cap=30s
```

确定性退避让同时失败的 N 个 worker 同一刻重试；全抖动把它们打散。

**重试预算**：每个任务有 `max_attempts`，再加一条全局约束——重试流量不超过正常流量的 10%（滑动窗口计数）。否则下游持续故障时，重试会放大故障，把「部分不可用」变成「完全不可用」。计数放共享存储（多 worker 用 Redis 滑动窗口，单机直接统计 `runs` 表近 1 分钟 `attempt > 1` 的行数）；超预算直接转 `dead`，不再排队。

**重试粒度：从检查点续跑，不从头重放**

任务重试若重新调 `runtime.run()`，整轮从头跑：已完成的 LLM 轮次重复调用（重复计费），已成功的工具靠 `tool_executions` 吸收。现有 `sessions.pending_state`（`trace_id` / `round_index` / `tool_rounds` / `remaining_calls`）本身就是轮次级检查点：worker 重领时，session 有 `pending_state` 就走 `resume()`，否则走 `run()`；`tool_executions` 再兜底保证同 `(run_id, tool_call_id)` 不重复产生副作用。只重做失败那一轮，不重跑整个任务。

### 5.5 工具副作用：at-most-once 升级成「至少一次 + 幂等执行」

这是全篇最关键的一节，直接回应 §1.5 的裂缝。

**问题**：`consume` 审批（`runtime.py:263`）和写 `tool` 消息（`runtime.py:279`）是两条独立语句，中间崩了 → 审批消费了、副作用可能已发生、对话里却没记录，`resume` 返 409 又不重放。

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
         不一致 → 参数漂移，拒绝复用：409 / 记 failed，不能拿旧结果顶新参数
     2b. 一致且 status='done' → 复用 result_json，不重跑（幂等命中）
     2c. 一致且 status='intent' → 上次结果未知，按工具类别处置（见下）
3. 若不存在 → 执行业务副作用
4. 提交事务（同一连接、同一事务）：
     UPDATE tool_executions SET status='done', result_json=?
     INSERT INTO messages (session_id, payload, ...)        -- tool 消息
     UPDATE approvals SET status='consumed', consumed_at=?  -- 审批消费
5. 崩溃恢复：重启扫 status='intent' 的记录
     → 副作用可能发生也可能没发生，取决于工具自身是否幂等
     → 幂等工具可直接重放；append 类靠存储层去重键吸收重复（见下）
```

**为什么必须比对指纹**：`(run_id, tool_call_id)` 是主键，但「同一次调用」这个假设会被打破——重放时消息被编辑、模型重新生成 tool_call 复用了 id、或调试手工触发。不复核参数就复用 `result_json`，等于把 `fs_write("a.txt")` 的结果拿去顶 `fs_write("b.txt")`，静默出错。

**按工具性质分三类**

| 类型 | 例子 | 策略 |
|---|---|---|
| 天然幂等（读） | `calculator`、`search`、`fs_read` | 可安全重试 |
| 可幂等化（写） | `fs_write`、`todo`、`remember` | 写入带 `(run_id, tool_call_id)` 去重键，重复被吸收 |
| 不可幂等（外部副作用） | 发消息、扣款、下单 | 不自动重试；保持 `consume` 的 at-most-once 闸门，崩溃后人工确认 |

**append 类工具光「带个键」没用，存储层得真接住**：`todo` 的 `TodoStore.add`（`builtin.py:153-210`）和 `remember` 调的 `MemoryStore.save`（`memory.py:124-137`）都走 `INSERT`，天然不幂等，重放多一条。落到表结构和唯一索引：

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

- 插入 `INSERT ... ON CONFLICT(session_id, origin_key) DO NOTHING`，影响 0 行就是已吸收，直接返回现有列表，不再加第二条。
- `fs_write` 覆盖写，天然幂等；`fs_read` 是读，都不用改。
- `ToolContext`（`registry.py:32-37`）现在只有 `session_id`/`user_id`/`memory`，要加 `run_id`、`tool_call_id` 才能把 `origin_key` 传下去。这处 §7 之前漏了，补上。
- 内存模式（`database_path is None`）下 `TodoStore` 走进程内 dict，没有唯一索引，去重得在 `add` 里自己判 `origin_key` 是否已见；或者干脆声明该模式不保证幂等。

**说句实话**：分布式里没有真正的 exactly-once。能做的是「至少一次投递 + 幂等执行」，对读工具和可幂等化的写工具表现为「效果上的一次」；对不可幂等的外部副作用，只能二选一——at-most-once（现状，宁可丢不可重）或 at-least-once（可能重复）。这个取舍得由业务明说，不能框架替你默认。

**顺带修缺陷 B**：把「审批消费 + 工具消息 + 执行记录」放进**同一个数据库事务**（`BEGIN IMMEDIATE`），要么都成要么都回退。回滚范围也从「按 `id >=` 删尾巴」改成「按 `run_id` 归属删」（给 `messages` 加 `run_id` 列），并发越界删除就没了。

**但「同一事务」在当前代码上落不了地**，这句得说透，不然就是空头支票。现状是每个存储类各开各的短连接：

| 类 | 打开连接的位置 |
|---|---|
| `ApprovalStore` | `approvals.py:94` |
| `SQLiteSessionStore` | `session_store.py:26` |
| `SQLiteMemoryStore` | `memory.py:119` |
| `SQLiteTraceStore` | `trace.py:58` |
| `TodoStore` | `builtin.py:181` |

`approvals.consume()` 自己 `with closing(connect())` 提交一次，`sessions.append_message()` 再开一次连接，两者不可能在同一事务里。要落地必须加一个显式数据库对象：

```python
# 新文件 app/core/db.py
class Database:
    """单连接（或连接池）+ 唯一的事务入口。"""
    def connect(self) -> sqlite3.Connection: ...          # 事务外：短连接，自动提交
    @contextmanager
    def transaction(self, conn: sqlite3.Connection | None = None):
        # 已在事务中 → 加入现有事务（可重入，不新开连接）
        # 否则 BEGIN IMMEDIATE ... COMMIT / ROLLBACK
```

改造要点：

1. 五个存储类接受**可选连接/事务参数**：`def consume(self, approval_id, *, conn=None)`，内部 `conn or self._connect()`。这是让多条语句落在同一事务的唯一办法。
2. `resume` 的崩溃窗口（`runtime.py:263` 消费 → `:279` 写 tool 消息）改成一个 `with db.transaction() as conn:` 包住「消费审批 + 写执行记录 + 写 tool 消息 + 落 run 状态」四步；`append_message`、`consume`、`tool_executions.finish` 都传 `conn`。
3. `AgentRuntime` 现在是同步 `def`、单线程顺序执行（`runtime.py:_execute_tool_call`），事务内别再嵌套加锁；`BEGIN IMMEDIATE` 持写锁，事务跨度只盖这几条写语句，别把 LLM 调用包进去。
4. 这属于 P2，但**比 `runs` 表更早被需要**：只要还在同一进程里跑，`PendingApproval` 裂缝就存在。至少要能讲清「共享连接 + 显式 transaction 上下文」这一层，别停在「放进同一个事务」这句话上。

---

## 6. 关键取舍与边界

### 6.1 为什么 409 不该自动重试

`openai_compatible.py:16` 把 409 列进可重试集合。409 是冲突，重试通常不改结果，还可能加剧冲突（并发写同一资源）。移出去。真正的瞬时冲突交给任务级重试 + 退避，并计入预算。

### 6.2 为什么不靠消息队列做幂等

队列 at-least-once 意味着**重复消费是常态**，幂等必须落在持久化状态里，不能指望队列的「恰好一次」（Kafka 事务也覆盖不了「数据库写入 + 外部副作用」这个组合）。`runs` 表的唯一索引才是幂等的真相来源，队列只管投递。

### 6.3 session 串行：为什么用部分唯一索引

- 现状只靠 `pending_state` 挡（`runtime.py:144`），两个并发普通请求完全不受约束。
- `idx_runs_one_active` 部分唯一索引，由数据库保证「同一 session 同时只有一个活跃任务」，不依赖应用层检查的时序，天然免疫并发。
- 代价：同 session 第二条消息会被拒或排队（返回 `409` 并提示前一个任务仍在执行）。这是**期望行为**——对话本来就是串行的。
- **必须显式判别，但别靠捕获异常判别**：同 session 有活跃任务时 `INSERT` 撞 `idx_runs_one_active` 抛 `IntegrityError`。`ON CONFLICT (session_id, idempotency_key) DO NOTHING` 只认幂等键那一条唯一约束，吸收不了这种情况。更关键的是 SQLite 对两类冲突返回的**错误码相同**（都是 2067 `SQLITE_CONSTRAINT_UNIQUE`），报错文本也只列列名、不给约束名（见 §5.3 实测），想按约束名 catch 再分别转码做不到；PostgreSQL 没这问题，`constraint` 字段直接给 `idx_runs_one_active`。所以 SQLite 下只能在 `BEGIN IMMEDIATE` 事务里**先 `SELECT` 活跃 run 再 `INSERT`**，按查询结果决定走 `409 session_busy` 还是 `409 fingerprint_mismatch`。索引仍保留，作用是并发穿透时抛异常报警，不是当正常分支用。

### 6.4 SQLite 的边界

README 说了「每次操作开短连接，不适合高写入并发」。单进程低并发下 SQLite 够用（`BEGIN IMMEDIATE` 提供写串行化）。多副本 worker 要迁 PostgreSQL：DDL 几乎不动（部分唯一索引、`ON CONFLICT` 都支持），换的是连接管理和锁实现。文档里直接写明「SQLite 是练习选型，不是生产选型」，比含糊其辞诚实。

### 6.5 可观测性

复用现有 `trace_events`（`observability/trace.py`），加字段和指标：

- 每个事件带 `run_id`、`attempt`、`worker_id`，和现有 `trace_id` 关联；
- 指标：队列深度、任务耗时分位、重试率、幂等命中率（重复请求被拦的次数）、死信数、租约超时回收次数、审批等待时长（从进入 `waiting_approval` 到决策）；
- 幂等命中必须打点——它是「客户端在重试」的风向标，突增说明上游或网络有问题。

---

## 7. 与现有代码的映射

| 改动 | 涉及文件 | 说明 |
|---|---|---|
| **共享事务入口** | 新 `app/core/db.py`；改 `approvals.py:94`、`session_store.py:26`、`memory.py:119`、`trace.py:58`、`builtin.py:181` | 各存储类目前各开短连接，**事务边界落不了地**；改成接受可选 `conn`，内部 `conn or self._connect()`，由 `Database.transaction()` 下发 |
| 新增 `runs` 表与状态机 | 新 `app/agent/runs.py` | 参照 `approvals.py` 的 CAS 写法；`next_attempt_at NOT NULL DEFAULT`，所有回 `queued` 的路径显式重置 |
| 新增 `tool_executions` 表 | 新 `app/agent/tool_executions.py` | 复用 `fingerprint_action`；**重放前比对 fingerprint** |
| append 工具去重键 | `builtin.py:153-210`、`memory.py:124-137` | `todos`/`memories` 加 `origin_key` 列 + 部分唯一索引；`TodoStore.add`、`MemoryStore.save` 走 `ON CONFLICT DO NOTHING` |
| `ToolContext` 增字段 | `registry.py:32-37` | 加 `run_id`、`tool_call_id`，否则去重键传不下去 |
| 幂等键归档任务 | 新 `app/worker.py` 或 `app/agent/archive.py` | 过期且终态的行搬到 `runs_archive`，否则同 key 永远命中旧 run |
| 两种冲突分判 | `main.py` 的 `send_message` | `BEGIN IMMEDIATE` 内先 `SELECT` 幂等键、再 `SELECT` 活跃 run、最后 `INSERT`；别靠 catch 异常区分（SQLite 错误码相同、文本只列列名） |
| `messages` 加 `run_id` | `session_store.py` | 回滚改为按归属删除；沿用现有 `_migrate` 增量迁移 |
| `send_message` 改登记任务 | `main.py:186-203` | 返回 `202` + `run_id` |
| 新增 `GET /runs/{id}` | `main.py` | 状态查询 |
| worker 入口 | 新 `app/worker.py` | 拉取 → 抢占 → 落状态；回收器把 `running` 改回 `queued` 时重置 `next_attempt_at` |
| worker 重领分派 | `app/worker.py` + `runtime.py` | session 有 `pending_state` → `resume()`，否则 `run()`（从检查点续跑，见 §5.4） |
| 审批超时扫描 | 新 `app/agent/runs.py` | `waiting_approval` 且审批过期 → `failed(approval_expired)`，放活跃槽 |
| 事务边界 | `approvals.py` + `session_store.py` + `runtime.py:263-279` | 消费审批、写工具消息、写执行记录放进同一事务；见 §5.5 |
| LLM 退避改造 | `openai_compatible.py:194-235` | 全抖动 + `Retry-After` + 移出 409 |
| 现有 `resume` 流程 | `runtime.py:194-303` | 复用，不改语义；触发方从 HTTP 变 worker，接口返 `202` + `run_id` |

**最小可行顺序**（每步都能独立验证）：

1. **P0 只做幂等**：加 `Idempotency-Key` + `runs` 表 + 唯一索引，执行仍同步。收益最大、风险最低，立刻消除重复执行。**顺序不能反**：异步化之后，重复投递会从「客户端手动重试」变成「队列常态重复消费」，那时还没幂等，副作用成倍放大。**注意**：`next_attempt_at` 必须在 `INSERT` 里写值，否则 P1 接上 worker 第一天，任务全领不到。
2. **P1 抽 worker**：`202` + 轮询、租约、崩溃回收（含重置 `next_attempt_at`）、审批超时扫描（`waiting_approval` 过期转 `failed` 放槽）。
3. **P2 事务与工具幂等表**：先抽 `Database.transaction()` + 给各存储类加 `conn` 参数，再改 `resume` 的 `runtime.py:263-279` 四步；同时修并发回滚越界。
4. **P3 增强**：SSE 流式、回调、按用户限流、迁 PostgreSQL、归档任务自动化。

---

## 8. 一句话总结

把 Agent 一次执行从「HTTP 请求生命周期里的一段同步代码」，改造成「一条有状态、可重放、可恢复的任务记录」：**API 只登记不执行，worker 凭租约执行，幂等靠数据库唯一索引 + 工具执行记录保证，重试靠分层退避 + 预算控制**。现有代码里的审批 CAS、动作指纹、整轮回滚和 `trace_id` 已经是这套体系的雏形，本文做的是把它们从「单进程内的局部机制」扩成「跨进程、可崩溃恢复的完整边界」。
