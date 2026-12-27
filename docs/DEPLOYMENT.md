# 部署、密钥与运维手册

## 1. 部署拓扑（NAS Same-Host Direct Deploy）

本项目采用单机常驻 Docker Compose 拓扑，运行在自托管 NAS 上：

- **`bridge-mcp`**：Python 3.12 精简容器，非 root 运行，挂载持久化命名卷 `dot-bridge-data:/data`。
  - 内网端口 `8765`（`/mcp`）：仅在 Compose 私有网络内对 `tunnel-client` 可见，**不映射到宿主机**。
  - 局域网端口 `8766`（`/api/*`, `/healthz`, `/readyz`）：映射到宿主机，供 Mac / 局域网工作站派单与查询。
- **`tunnel-client`**：官方镜像 `ghcr.io/openai/tunnel-client`（锁定版本或明确标签），通过纯出站 HTTPS 连接 OpenAI 控制面，并将请求转发至 `http://bridge-mcp:8765/mcp`。

## 2. 密钥与环境变量清单（仅列名称，绝不存值）

生产部署时，在 **Forgejo 仓库 → Settings → Actions → Secrets** 配置以下 3 个仓库级 Secret（本地测试则写在仓库外、被 `.gitignore` 忽略的 `.env` 中）：

| 变量名 | 用途 | 如何获取 / 生成 |
| :--- | :--- | :--- |
| `OPENAI_TUNNEL_ID` | OpenAI Secure MCP Tunnel ID（`tunnel_...`） | OpenAI Platform → Tunnels 创建后复制 |
| `OPENAI_TUNNEL_API_KEY` | 仅含 `Tunnels` 权限的受限 API Key（`sk-...`） | OpenAI Platform → API Keys 创建受限 Key |
| `BRIDGE_DISPATCH_TOKEN` | 局域网派单 API 的 Bearer 鉴权密钥 | 本地运行 `openssl rand -hex 32` 生成，NAS 与 Mac CLI 共用 |

其余非敏感配置见 `.env.example`（如 `LAN_API_PORT`、`ALLOWED_CALLBACK_HOSTS`、`ALLOW_PRIVATE_CALLBACK_IPS`、`LOG_LEVEL`）。

## 3. Forgejo CI/CD 规划（Phase 3 落地）

- **Runner 标签**：`[self-hosted, linux, docker]`
- **触发矩阵**：
  - `pull_request`（目标 `dev` / `main`）与 `push` 到 `dev`：仅执行代码静态检查、`docker compose config`、镜像构建测试；**禁止访问生产 Secrets 或替换线上容器**。
  - `push` 到 `main` 与手动 `workflow_dispatch`：同机构建带 `${{ github.sha }}` 不可变标签的镜像 → 安全写入受限权限（`chmod 600`）运行时 `.env` → `docker compose up -d` → 轮询 `/healthz` 与 `/readyz` 直至就绪；失败时输出脱敏容器状态与有限日志尾部。
- **GitHub 镜像仓**：仅作为代码备份与后续开源展示，**不配置可执行生产部署 workflow**。

## 4. 首次在 ChatGPT / Dot 侧完成绑定与订阅

NAS 容器就绪（`/readyz` 返回 `200`）后：

1. 打开 ChatGPT（开启 Developer mode）→ 自定义 MCP Connector → 选择 **Tunnel** → 填入你的 `OPENAI_TUNNEL_ID` 并保存。
2. 在你的私人 **Dot** 会话中发送订阅指令（可按需微调）：
   > 请连接我的 `dot-bridge` MCP，订阅 `task.dispatched` 事件（`queue_id` 为 `default`）。
   > 每次收到 `task.dispatched` 事件时：
   > 1. 调用 `get_task` 读取对应 `task_id` 的任务要求与上下文；
   > 2. 按任务要求调用子代理完成分析或实现（仅在明确授权的范围内执行，不得外泄凭据）；
   > 3. 完成后调用 `report_task_result` 将 `summary`、`details` 和相关产出回传。
3. 验证激活：在 Mac 运行 `dot-bridge status`，确认 `active_subscriptions >= 1`。

## 5. 备份与恢复（D1 数据面）

- **需要保护的资产**：Docker named volume `dot-bridge-data` 中的 `/data/state.sqlite`（以及仓库外的 3 个运行密钥）。
- **备份方式**：使用 SQLite `.backup` 在线热备或停服复制 `state.sqlite` 到 NAS 常规备份目录（建议每日备份，保留最近 7 份）。
- **恢复方式**：
  1. 停止 `bridge-mcp` 容器；
  2. 将已校验可读的备份文件恢复回 `/data/state.sqlite`；
  3. 重启服务并检查 `/readyz`；若超过订阅 TTL，在 Dot 中重新触发一次订阅即可恢复事件通道。

## 6. 回滚

- 所有生产镜像均保留 `dot-bridge:<commit-sha>` 不可变标签。
- 发布异常时，指定上一个已知健康的镜像 SHA 重新执行 `docker compose up -d` 并验证 `/readyz`。
