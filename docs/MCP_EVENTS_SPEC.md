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
    "task_id": "task_<32hex>",
    "kind": "task_dispatch",
    "source": "t3"
  }
}
```

投递状态机：
- `2xx` → `received`
- `410` → `rejected` 并自动删除失效订阅
- `408 / 429 / 5xx / 网络异常` → 指数退避重试（最多 3 次：2s / 4s / 8s），超限标 `exhausted`
- 其他 `4xx` / 禁止重定向 `3xx` → `rejected` / `blocked`

## 3. MCP Tools 契约（供 Dot 调用）

1. **`get_task`**（`readOnlyHint: true, openWorldHint: false`）
   - 入参：`{ "task_id": "task-<32hex>" }`
   - 行为：读取该任务详情（`task_id`, `source`, `title`, `instructions`, `context`, `reply_hint`, `created_at`, `status`），并将任务状态从 `dispatched` / `queued` 推进到 `acknowledged`（记录 `read_at`）。
   - 安全提示：返回字段中显式标注任务文本属于用户本地工作站提交的数据，不隐含跳过用户的显式边界策略。

2. **`report_task_result`**（`readOnlyHint: false, idempotentHint: true, openWorldHint: false`）
   - 入参：
     ```json
     {
       "task_id": "task-<32hex>",
       "status": "completed | failed | needs_input",
       "summary": "简明结论（<= 4000 bytes）",
       "details": "完整输出、补丁或步骤（<= 131072 bytes）",
       "artifacts": [
         { "kind": "diff | branch | pr | note", "value": "..." }
       ]
     }
     ```
   - 行为：校验 `task_id` 存在，写入 `task_results` 表并更新任务状态与 `completed_at`，返回 `{ "ok": true, "task_id": "...", "status": "..." }`。

3. **`list_pending_tasks`**（`readOnlyHint: true, openWorldHint: false`）
   - 入参：`{ "limit": 10 }`（可选，1–50，默认 10）
   - 行为：返回最近尚未 `completed` 的任务元数据（不含大段 `details`），方便 Dot 在断线重连后补查遗漏任务。

## 4. 局域网管理与派单 API（供 Mac CLI / 本地 Agent 调用）

- **监听端口**：`LAN_API_PORT`（默认 `8766`，映射到 NAS 宿主机局域网端口）。
- **鉴权**：除 `/healthz` 外，所有 `/api/*` 请求必须携带 `Authorization: Bearer <BRIDGE_DISPATCH_TOKEN>`（恒定时间校验）。
- **端点清单**：
  - `GET /healthz`：无需鉴权，返回 `{"ok": true}`。
  - `GET /readyz`：无需鉴权（只返回脱敏健康指标），检查 DB、worker、配置有效，返回 `200` 或 `503`。
  - `POST /api/tasks`：创建并派发任务。
    - 请求体：`{ "source": "t3", "title": "...", "instructions": "...", "context": {...}, "reply_hint": "...", "idempotency_key": "..." }`
    - 行为：幂等校验 → 落库 → 若存在活跃订阅则写入 `outbox` 立即异步投递 → 返回 `task_id`、`status`、`delivery_scheduled`（`true`/`false`）。
  - `GET /api/tasks`：分页列出最近任务元信息（支持 `?status=&limit=`，默认不回显大段正文）。
  - `GET /api/tasks/<task_id>`：查询单个任务的完整状态、投递记录以及 Dot 回传的 `result`。
  - `GET /api/status`：返回服务版本、活跃订阅数（不含 URL/密钥）、各状态任务统计、outbox 统计。
