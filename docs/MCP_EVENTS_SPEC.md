# MCP Events 与双向桥接协议规范

本文档固化经真机验证的 OpenAI MCP Events 线协议与 `dot-bridge` 双向接口契约，供后端实现与独立审查直接对照。

## 1. MCP Streamable HTTP 传输约定

- **监听端口**：`MCP_PORT`（默认 `8765`，仅在 Docker 内网供 `tunnel-client` 访问，**不映射到宿主机外部网卡**）。
- **端点**：`POST /mcp`（JSON-RPC 2.0，单次请求返回 JSON 响应）。
- **协议版本**：同时支持 MCP `2026-07-28`（`server/discover`）与 `2025-03-26`（`initialize`），在两种发现路径中均广播 `capabilities: { "tools": {}, "events": {} }`。

### 1.1 `initialize`

响应示例：

```json
{
  "protocolVersion": "2025-03-26",
  "capabilities": {
    "tools": {},
    "events": {}
  },
  "serverInfo": {
    "name": "dot-bridge",
    "version": "0.1.0"
  }
}
```

- 同时支持 `notifications/initialized`（无 `id` 通知返回 `202 Accepted` 或 `204`）和 `ping`（返回 `{}`）。

## 2. MCP Events 契约

### 2.1 `events/list`

暴露一个核心事件通道：

- **Event name**：`task.dispatched`
- **Delivery**：`["webhook"]`
- **inputSchema**（订阅作用域）：
  ```json
  {
    "type": "object",
    "properties": {
      "queue_id": { "type": "string", "enum": ["default"] }
    },
    "required": ["queue_id"],
    "additionalProperties": false
  }
  ```
- **payloadSchema**（事件最小载荷，不含正文）：
  ```json
  {
    "type": "object",
    "properties": {
      "queue_id": { "type": "string", "enum": ["default"] },
      "task_id": { "type": "string", "pattern": "^task-[a-f0-9]{32}$" },
      "kind": { "type": "string", "enum": ["task_dispatch"] },
      "source": { "type": "string" }
    },
    "required": ["queue_id", "task_id", "kind", "source"],
    "additionalProperties": false
  }
  ```

### 2.2 `events/subscribe`

请求 `params`：

```json
{
  "name": "task.dispatched",
  "arguments": { "queue_id": "default" },
  "delivery": {
    "mode": "webhook",
    "url": "https://connectors.api.openai.com/...",
    "secret": "whsec_<base64>"
  },
  "cursor": null,
  "ttlMs": 86400000
}
```

服务端处理要求：
1. 校验 `name == "task.dispatched"`、`arguments.queue_id == "default"`、`delivery.mode == "webhook"`。
2. 校验 `delivery.url`：必须是 ASCII `https://`，无用户名/密码，端口为空或 `443`，域名精确命中 `ALLOWED_CALLBACK_HOSTS`（默认 `connectors.api.openai.com`）。
3. 校验 `delivery.secret`：前缀为 `whsec_`，去掉前缀后严格 base64 解码长度为 **24–64 字节**。
4. 触发同步 **Verification Challenge**：
   - 生成随机 `challenge` 字符串；
   - 发送签名 POST 至 `delivery.url`，请求体：
     ```json
     {"type": "verification", "challenge": "<nonce>"}
     ```
   - 要求在 12 秒内返回 HTTP 2xx 且 JSON 中 `challenge` 与发出值恒定时间相等（`hmac.compare_digest`）；失败则返回 JSON-RPC 错误 `-32015`。
5. 单活跃订阅策略（防重复派单）：同一 `queue_id` 仅保留一个活跃订阅（新订阅通过 challenge 后替换/覆盖同 ID，或通过显式配置支持替换旧订阅，需明确记录行为）。
6. 持久化订阅（`id`, `queue_id`, `host`, `url`, `secret`, `previous_secret`, `expires_at`, `verified_at`），返回：
   ```json
   {
     "id": "<subscription_id>",
     "refreshBefore": "2026-12-28T10:00:00.000Z",
     "cursor": null,
     "truncated": false
   }
   ```

订阅建立或续订时，若该订阅没有 `pending` 或 `attempting` 事件，从未读取的 `queued` 任务中选取最早一条无投递记录或记录为 `cancelled` / `exhausted` / `rejected (HTTP 410)` 的任务。最多补发一条唤醒，使用新事件 ID，重置尝试次数，立即排队。Dot 醒来后批量处理其余积压。

### 2.3 `events/unsubscribe`

删除对应订阅，并将该订阅在 `outbox` 中所有 `pending` / `attempting` 记录标记为 `cancelled`，返回 `{}`。

### 2.4 Standard Webhooks 签名与投递格式

对 `challenge` 与正式事件均使用完全一致的签名规则：

- `body`：紧凑 UTF-8 JSON（`sort_keys=True, separators=(",", ":")`）
- `ts`：当前 Unix 秒整数字符串
- `msg_id`：`verify_<nonce>`（校验）或 `evt_<hex>`（事件）
- 待签字节：`f"{msg_id}.{ts}.".encode("ascii") + body`
- 密钥：`base64.b64decode(secret[6:])`
- 签名：`v1,<base64(HMAC-SHA256(key, 待签字节))>`（若存在未过期的轮换旧密钥，以空格拼接第二个 `v1,...`）
- HTTP 请求头：
  - `Content-Type: application/json`
  - `webhook-id: <msg_id>`
  - `webhook-timestamp: <ts>`
  - `webhook-signature: <sig>`
  - `X-MCP-Subscription-Id: <subscription_id>`

正式事件 JSON 请求体：

```json
{
  "eventId": "evt_<hex>",
  "name": "task.dispatched",
  "timestamp": "2026-12-27T10:00:00.000Z",
  "cursor": null,
  "data": {
    "queue_id": "default",
    "task_id": "task-<32hex>",
    "kind": "task_dispatch",
    "source": "t3"
  }
}
```

投递状态机：
- `2xx` → `received`
- `410` → `rejected` 并自动删除失效订阅
- `408 / 429 / 5xx / 网络异常` → 依次等待 5、15、45、120 秒，含首次共尝试 5 次，超限标 `exhausted`。有效的 `Retry-After`（非负整数秒或 HTTP 日期）限制在 1–300 秒，取其与本轮基础等待时间的较大值。无效值忽略。
- 其他 `4xx` / 禁止重定向 `3xx` → `rejected` / `blocked`

## 3. MCP Tools 契约（供 Dot 调用）

1. **`get_task`**（`readOnlyHint: true, openWorldHint: false`）
   - 入参：`{ "task_id": "task-<32hex>" }`
   - 返回任务正文、元数据及 `claimed`、`already_claimed`、`lease_until`。对 `queued`、`dispatched` 或无有效租约的 `acknowledged` 原子领取，设置 `acknowledged`，保留首次 `read_at`，取消待发送事件。仅领取成功时返回 `claimed: true`、`already_claimed: false` 与新 `claim_token`。
   - 租约有效时重读返回 `claimed: false`、`already_claimed: true`，不续租。终态及 `needs_input` 只读，两标记均为 false。仅在领取成功后执行任务。
   - 安全提示：返回字段中显式标注任务文本属于用户本地工作站提交的数据，不隐含跳过用户的显式边界策略。

2. **`report_task_result`**（`readOnlyHint: false, idempotentHint: true, openWorldHint: false`）
   - 入参：
     ```json
     {
       "task_id": "task-<32hex>",
       "claim_token": "clm_<32hex>",
       "status": "completed | failed | needs_input",
       "summary": "简明结论（<= 4000 bytes）",
       "details": "完整输出、补丁或步骤（<= 131072 bytes）",
       "artifacts": [
         { "kind": "diff | branch | pr | note", "value": "..." }
       ]
     }
     ```
   - `claim_token` 可选，兼容旧客户端。非终态写入只要提供 `claim_token` 均与当前持有令牌恒定时间校验，不符拒绝；写入 `needs_input` 时清空租约、记录首次 `needs_input_at` 并保留令牌供持有者继续完成；终态（`completed` / `failed` / `superseded` / `cancelled`）清除租约与令牌，令牌不保存到结果。`completed` / `failed` 终态仅接受相同结果的幂等重放，`superseded` / `cancelled` 终态拒绝一切迟到上报。
   - 行为：校验 `task_id` 存在，写入 `task_results` 表并更新任务状态与 `completed_at`，返回 `{ "ok": true, "task_id": "...", "status": "..." }`。

3. **`list_pending_tasks`**（`readOnlyHint: true, openWorldHint: false`）
   - 可选参数示例（均为默认值）`{"limit":10,"offset":0,"include_needs_input":false,"include_leased":false}`。limit 为 1–50，offset 为非负整数，两开关仅接受布尔值。
   - 返回 `{"tasks":[...],"has_more":false,"needs_input_count":0}`。任务元数据含 `lease_until`，不含令牌。计数覆盖整个队列。
   - 按 `t.rowid ASC` 最旧优先，默认仅列可领取任务。开关分别纳入等待输入和有效租约的任务。始终排除终态（`completed`、`failed`、`superseded`、`cancelled`）。批量领取后从 offset 0 继续查询，避免队列缩短导致跳项。

## 4. 局域网管理与派单 API（供 Mac CLI / 本地 Agent 调用）

- **监听端口**：`LAN_API_PORT`（默认 `8766`，映射到 NAS 宿主机局域网端口）。
- **鉴权与 CORS**：
  - 除 `/healthz`、`/readyz` 与 `OPTIONS` 预检外，所有 `/api/*` 请求必须携带 `Authorization: Bearer <BRIDGE_DISPATCH_TOKEN>`（恒定时间校验）。
  - LAN `/api/*` 采用严格 `Origin` 白名单（默认允许 `t3code://app`、`http(s)://localhost[:port]`、`http(s)://127.0.0.1[:port]`，以及 `BRIDGE_CORS_ORIGINS` 显式配置项；严禁 `*`）。当打包态桌面端剥离出站 `Origin` 头时，LAN `/api/*` 返回精确字面量 `Access-Control-Allow-Origin: t3code://app`（`OPTIONS` 返回 `204` 且不带 `Content-Length`，`GET`/`POST` 仍强制 Bearer 鉴权）。显式非白名单、`null` 或重复 `Origin` 在 `OPTIONS` 及 `POST /api/tasks/<task_id>/(reply|cancel)` 上返回 `403`，且不回显任何 CORS 头。`/mcp`、`/healthz`、`/readyz` 始终零 CORS 头。
- **端点清单**：
  - `GET /healthz`：无需鉴权，返回 `{"ok": true}`。
  - `GET /readyz`：无需鉴权（只返回脱敏健康指标），检查 DB、worker、配置有效，返回 `200` 或 `503`。
  - `POST /api/tasks`：创建并派发任务。
    - 请求体：`{ "source": "t3", "title": "...", "instructions": "...", "context": {...}, "reply_hint": "...", "idempotency_key": "..." }`
    - 行为：幂等校验 → 落库 → 若存在活跃订阅则写入 `outbox` 立即异步投递 → 返回 `task_id`、`status`、`delivery_status`、`delivery_scheduled`（`true`/`false`）。
  - `GET /api/tasks`：按 `t.rowid DESC` 最新优先分页列出任务元信息（支持 `?status=&limit=&offset=`，默认不回显大段正文，附带 `needs_input_at`、`parent_task_id`、`superseded_by_task_id`、`cancel_reason`、`result_summary`）。
  - `GET /api/tasks/<task_id>`：查询单个任务的完整状态（含上述增量字段）、投递记录以及 Dot 回传的 `result`。
  - `POST /api/tasks/<task_id>/reply`：对处于 `needs_input` 的任务原子回复并续派新任务。
    - 请求体：`{ "idempotency_key": "<非空≤256B>", "reply": "<非空≤16384B>", "source": "t3" }`（`source` 可选，默认 `"t3"`，须在允许来源列表内；未知字段返回 `400`）。
    - 行为：单一 `BEGIN IMMEDIATE` 事务内将原单置为 `superseded`（写 `completed_at`、`superseded_by_task_id`，清 `claim_token`/`lease_until`，取消原单待发 outbox），同时创建关联续单（`parent_task_id = old_task_id`，正文整合原始指令、上轮问题摘要/详情与用户答复并受 `MAX_INSTRUCTIONS_BYTES` 与链深度 ≤ 10 限制），写入 outbox 触发唤醒并返回 `201`；相同 `idempotency_key` 与载荷重放返回 `200`；非 `needs_input` 或键/载荷冲突或超深度返回 `409` `{"error": "conflict", "status": "<current_status>"}`；不存在返回 `404`；容量不足回滚并返回 `503`。
  - `POST /api/tasks/<task_id>/cancel`：对处于 `needs_input` 的任务原子取消关闭。
    - 请求体：`{ "idempotency_key": "<可选≤256B>", "reason": "<可选≤1024B>" }`（未知字段返回 `400`）。
    - 行为：单一 `BEGIN IMMEDIATE` 事务内将原单置为 `cancelled`（写 `completed_at`、`cancel_reason`，清 `claim_token`/`lease_until`，取消原单待发 outbox）并返回 `200`；相同非空 `idempotency_key` 与 `reason` 重放返回 `200`；非 `needs_input` 或冲突返回 `409` `{"error": "conflict", "status": "<current_status>"}`；不存在返回 `404`。
  - `GET /api/status`：返回服务版本、活跃订阅数（不含 URL/密钥）、各状态任务统计、outbox 统计。
