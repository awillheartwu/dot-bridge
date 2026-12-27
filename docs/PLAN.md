# dot-bridge 完整实施计划（v0.1.0）

## 1. 目标与边界

搭建一套 **NAS 7×24 常驻桥接中枢 + Mac 轻量派单 CLI + Mac T3 Code MCP** 的混合双向工作流：

1. **本地 → 云端 Dot（主动唤醒）**：Mac 上的主力模型（T3 Code / Codex / Antigravity）在完成方案设计后，通过 `dot-bridge` CLI 向 NAS 派发任务单；NAS 上的 `bridge-mcp` 落库并通过 OpenAI **MCP Events**（Standard Webhooks HMAC-SHA256）推送事件，直接唤醒云端 ChatGPT Dot。
2. **云端 Dot → 本地（拉取与回传）**：Dot 收到事件后通过 **OpenAI Secure MCP Tunnel** 调用 `bridge-mcp` 只读工具拉取任务详情，拉起子代理完成任务后，调用 `report_task_result` 将结构化结果回传到 NAS（Mac 在线时也可配合 T3 Code 内置 MCP 直接回复原线程）。
3. **安全与可公开原则**：仓库内零硬编码隐私/密钥/私有域名/内网 IP；仅开放受控任务与结果工具，不开放任意 Shell 执行。

## 2. 目录规划（目标结构）

```text
dot-bridge/
├── AGENTS.md
├── README.md
├── .env.example
├── .gitignore
├── .dockerignore
├── Dockerfile
├── docker-compose.yml
├── bridge_mcp/
│   ├── __init__.py
│   ├── __main__.py
│   ├── config.py          # 环境变量加载与校验（零硬编码）
│   ├── db.py              # SQLite WAL 初始化、迁移与状态读写
│   ├── signing.py         # whsec_ 校验与 Standard Webhooks HMAC-SHA256 签名
│   ├── webhook.py         # 允许域名校验、HTTPS 投递、challenge 校验与 outbox 重试器
│   ├── mcp_handler.py     # JSON-RPC 2.0: initialize / ping / tools/* / events/*
│   ├── lan_api.py         # 局域网 Bearer 鉴权 API (/api/tasks, /api/status)
│   └── server.py          # HTTP 路由分发 (/mcp, /api/*, /healthz, /readyz) + 后台 outbox 线程
├── cli/
│   └── dot_bridge.py      # Mac/Linux 无依赖 CLI (send / status / result / list / wait)
├── docs/
│   ├── project-profile.md
│   ├── PLAN.md
│   ├── MCP_EVENTS_SPEC.md
│   └── DEPLOYMENT.md
├── .forgejo/
│   └── workflows/
│       └── ci-deploy.yml  # Phase 3 落地：NAS 同机构建、校验、部署与就绪检查
└── tests/                 # Phase 4 收尾阶段由大肥鲸按清单集中补充核心单测
```

## 3. 分阶段实施路线与角色分工

| 阶段 | 负责角色 | 核心交付物 | 完成判据 |
| :--- | :--- | :--- | :--- |
| **Phase 0：预热建基**（当前） | 编排猫猫 | 项目目录、Git 规范邮箱、`AGENTS.md`、定位卡、`PLAN.md`、`MCP_EVENTS_SPEC.md`、`DEPLOYMENT.md`、双远程建仓、T3 注册项目与对话迁移、后端龙定时派发 | 文档齐备、隐私扫描通过、`dev` 推至双远程、定时任务生效 |
| **Phase 1：核心实现** | 后端龙（`codex` · `gpt-6.3-astra` medium，隔离 `worktree`） | `bridge_mcp/` 全模块、`cli/dot_bridge.py`、`Dockerfile`、`docker-compose.yml`、静态检查通过 | `python3 -m py_compile`、`docker compose config`、本地端到端 mock 闭环验证通过 |
| **Phase 2：独立安全复审** | 审核龙（`codex` · `gpt-6.3-astra` medium，全新只读） | 针对鉴权、HMAC 签名、域名白名单、SQLite 并发/幂等、Docker 安全、隐私边界的独立审计报告 | 零 P0/P1 阻断项（最多 2 轮审修） |
| **Phase 3：NAS CI/CD 与真机闭环** | 编排猫猫（主导配置与指导用户填 Secrets） | `.forgejo/workflows/ci-deploy.yml`、指导用户在 Forgejo 填 3 个 Secrets、合 `main` 首次部署、在 ChatGPT 绑定 Tunnel 并执行一次真实 Dot 订阅与双向派单验收 | NAS `/healthz` + `/readyz` 通过、真实 Dot 事件唤醒 + 回传闭环成功 |
| **Phase 4：v0.1.0 收尾与开源准备** | 编排猫猫定清单 + 大肥鲸（谷价）补单测 | 核心单测（签名、challenge、订阅/退订、幂等、Bearer 鉴权、结果回传）、全仓隐私与历史复查、确认后可将 GitHub 切为 Public | 全量测试与隐私复查通过、用户确认后发布 `v0.1.0` |

## 4. 关键设计决策（给后端龙的明确约束）

1. **零外部 Python 运行时依赖**：`bridge_mcp/` 与 `cli/dot_bridge.py` 仅使用 Python 3.12+ 标准库（`http.server` / `http.client` / `ssl` / `sqlite3` / `hmac` / `hashlib` / `base64` / `json` / `threading`），Docker 镜像基于精简 `python:3.12-slim`，构建快、无供应链臃肿。
2. **明确分离 Liveness 与 Readiness**：
   - `GET /healthz`：进程存活即返回 `200`（不泄露内部状态）。
   - `GET /readyz`：检查 SQLite 可读写、后台 outbox worker 存活、允许回调域已配置；同时返回脱敏摘要（`active_subscriptions_count`、`outbox_counts`，绝不返回 URL/密钥/正文）。
3. **双向任务状态机**：
   - `queued`（已入库）→ `dispatched`（Webhook 收到 2xx，或 `no_subscription` / `delivery_failed`）→ `acknowledged`（Dot 调用 `get_task` 读取过）→ `completed` / `failed`（Dot 调用 `report_task_result` 写入结构化结果）。
4. **安全底线**：
   - `/mcp` 端点：仅面向 Docker 内网的 `tunnel-client` 暴露（容器不向宿主机暴露 `/mcp` 端口，或由内部路由隔离；宿主机仅暴露局域网派单端口或单独区分端口！**推荐双监听端口**：`MCP_PORT=8765` 仅限 Docker 内网供 `tunnel-client` 访问，`LAN_API_PORT=8766` 映射给局域网并强制要求 `Authorization: Bearer <BRIDGE_DISPATCH_TOKEN>`）。
   - 回调白名单：仅允许 `ALLOWED_CALLBACK_HOSTS`（默认 `connectors.api.openai.com`）上的 `https://` URL，禁止重定向（3xx 视作失败）、禁止 URL 嵌凭据、禁止非 443 端口。
   - **Redir-Host 路由兼容**：由于生产路由器为 Redir-Host 模式，DNS 返回真实公网 IP；仍保留基本非公网 IP 拦截开关（`ALLOW_PRIVATE_CALLBACK_IPS=false` 默认开启防 SSRF，并保留显式开关以兼容未来 Fake-IP 环境）。
5. **幂等与防刷**：
   - 派单必须带 `source`（`manual|t3|codex|antigravity|claude|other`）+ `idempotency_key`（缺失时由 CLI 自动生成）。同 `(source, idempotency_key)` 相同正文幂等返回原 `task_id`，不同正文返回 `409 Conflict`。
   - 单任务正文上限 `65536` UTF-8 字节（足够容纳清晰需求与上下文摘要，同时防滥用）；历史任务保留上限可配置（默认 `2000` 条）。
6. **容器安全与数据卷**：
   - 容器以非 root 用户运行；数据卷挂载 `/data` 存放 `state.sqlite`；`tunnel-client` 与 `bridge-mcp` 在同一 Compose 网络内通信，`tunnel-client` 通过环境变量读取 `CONTROL_PLANE_TUNNEL_ID` 与 `CONTROL_PLANE_API_KEY`。

## 5. 风险与回滚

- **风险 1（Dot 订阅 TTL 过期）**：`events/subscribe` 返回 `refreshBefore`（如 24h），Dot 会按协议续订；若过期导致派单无活跃订阅，LAN API 明确返回 `delivery_status: "no_subscription"`，不静默吞掉任务。
- **风险 2（重复触发死循环）**：事件仅在任务首次创建时入 outbox，outbox 重试最多 3 次（指数退避 2s/4s/8s），HTTP `410 Gone` 自动清理失效订阅。
- **回滚**：NAS 镜像始终带 `${{ github.sha }}` 不可变标签，出问题切回上一个 SHA 镜像重启即可；SQLite 变更遵循向后兼容，部署前可备份 `/data/state.sqlite`。
