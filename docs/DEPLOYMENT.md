# 部署、密钥与运维手册

## 1. 部署拓扑（NAS / Linux 单机 Docker Compose）

本项目采用单机常驻 Docker Compose 拓扑（支持任意 Linux 主机或 NAS）：

- **`bridge-mcp`**：Python 3.12 精简容器，非 root 运行，只读根文件系统（`read_only: true` + `no-new-privileges:true`），挂载持久化命名卷 `dot-bridge-data:/data`。
  - 内网端口 `8765`（`/mcp`）：仅在 Compose 私有网络内对 `tunnel-client` 可见，**不映射到宿主机**。
  - 局域网端口 `8766`（`/api/*`, `/healthz`, `/readyz`）：通过 `${LAN_API_BIND_IP:-0.0.0.0}:${LAN_API_PORT:-8766}` 映射到宿主机，供工作站派单与查询。
- **`tunnel-client`**：官方镜像 `ghcr.io/openai/tunnel-client:latest`（可通过 `TUNNEL_CLIENT_IMAGE` 锁定版本），通过纯出站 HTTPS 连接 OpenAI 控制面，并将请求转发至 `http://bridge-mcp:8765/mcp`。

## 2. 密钥与环境变量清单（仅列名称，绝不存值）

生产部署时，在 **Forgejo 仓库 → Settings → Actions → Secrets**（或宿主机受保护的 `.env`）配置以下 3 个密钥：

| 变量名 | 用途 | 如何获取 / 生成 |
| :--- | :--- | :--- |
| `OPENAI_TUNNEL_ID` | OpenAI Secure MCP Tunnel ID（`tunnel_...`） | OpenAI Platform → Tunnels 创建后复制（需使用 `Tunnels Read + Manage` 创建） |
| `OPENAI_TUNNEL_API_KEY` | 运行时受限 API Key（`sk-...`） | OpenAI Platform → API Keys 创建，**仅授予 `Tunnels Read + Use`，不要给 `Manage`** |
| `BRIDGE_DISPATCH_TOKEN` | 局域网派单 API 的 Bearer 鉴权密钥 | 本地运行 `openssl rand -hex 32` 生成（64 位十六进制），NAS 与工作站 CLI 共用 |

其余非敏感配置见 `.env.example`（`LAN_API_PORT`、`LAN_API_BIND_IP`、`TASK_LEASE_SECONDS`、`BRIDGE_CORS_ORIGINS`、`ALLOWED_CALLBACK_HOSTS`、`ALLOW_PRIVATE_CALLBACK_IPS`、`SUBSCRIPTION_MAX_TTL_SECONDS`、`MAX_TASKS_STORED`、`MAX_INSTRUCTIONS_BYTES`、`LOG_LEVEL`、`HTTP_PROXY`、`HTTPS_PROXY`、`TUNNEL_CLIENT_IMAGE`）。

- `LAN_API_BIND_IP` 默认 `0.0.0.0`（监听宿主机全部 IPv4 接口）；生产环境建议绑定到可信局域网网卡 IP 并配合防火墙限制来源。
- `TASK_LEASE_SECONDS` 默认 `900`（允许 `30–86400` 秒）。超时后其他 worker 可重新领取，租约到期本身不会触发新 Webhook 事件。
- `BRIDGE_CORS_ORIGINS` 默认为空（已内置允许 `t3code://app` 及 `localhost`/`127.0.0.1`）；如需放行其他受信任局域网前端来源，可用逗号分隔填写精确 `scheme://host[:port]`（严禁 `*`）。
- **从旧版升级**：升级前先备份数据库；启动时自动幂等补齐增量列（`lease_until`、`claim_token`、`needs_input_at`、`parent_task_id`、`superseded_by_task_id`、`cancel_reason`、`action_payload`、`followup_depth`），老记录保持向后兼容，升级前建议确认在途任务已收尾。

## 3. 手动快速部署（不依赖 Forgejo CI）

在 Linux / NAS 宿主机直接通过 Docker Compose 启动：

```bash
git clone <repo-url> dot-bridge && cd dot-bridge
umask 077 && cp .env.example .env
# 编辑 .env 填入 OPENAI_TUNNEL_ID、OPENAI_TUNNEL_API_KEY、BRIDGE_DISPATCH_TOKEN（chmod 600）
docker compose --env-file .env up -d --build
docker compose ps
```

确认 `bridge-mcp` 状态为 `healthy` 且 `tunnel-client` 为 `running`。本地运行核心单测（Python 3.12+）：

```bash
python3.12 -m unittest discover -s tests -v
```

## 4. Forgejo NAS CI/CD（Same-Host Direct Deploy）

工作流位于 `.forgejo/workflows/ci-deploy.yml`，使用 `[self-hosted, linux, docker]` Runner（自动跳过不受信任的 fork PR）：

- **`push`（`dev`）与 `pull_request`（`dev` / `main`）**：执行脚本语法检查、`docker compose --env-file .env.example config --quiet`、构建一次性镜像、在隔离容器（`--network none`）内执行 Python 3.12 编译/导入校验与全套 `unittest` 行为单测，完成后清理临时镜像；**绝不访问生产 Secrets 或触碰线上容器**。
- **`push`（`main`）与 `main` 分支手动 `workflow_dispatch`**：
  1. 同机构建不可变 `dot-bridge:<commit-sha>` 镜像并在容器内跑通全部 `unittest`；
  2. 以 `umask 077` / `chmod 600` 写入临时 `.env`（透传 3 个 Secrets 及可选仓库 `vars`：`LAN_API_PORT`、`LAN_API_BIND_IP`、`TASK_LEASE_SECONDS`、`BRIDGE_CORS_ORIGINS`、`ALLOWED_CALLBACK_HOSTS` 等），步骤结束在 `always()` 中删除 `.env`；
  3. 拉取 `tunnel-client` 并执行 `docker compose up -d --no-build --remove-orphans`，轮询 `/healthz` + `/readyz` 与 `tunnel-client` 稳定运行；
  4. 成功则打 `dot-bridge:latest` 标签，并仅保留 `latest`、运行中镜像及最近 **3 个** SHA 镜像标签；失败则输出脱敏诊断日志并自动回滚到上一个健康镜像。
- **GitHub 镜像仓**：仅作为公开代码镜像，**不配置生产自动部署 workflow**。

## 5. 在 ChatGPT / Dot 侧完成绑定、订阅与端到端验收

参考官方文档 [OpenAI Secure MCP Tunnels](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)，在宿主机容器就绪后执行：

1. **绑定 Tunnel（ChatGPT 网页端）**：
   - 登录 `chatgpt.com`（确认账号工作区与创建 Tunnel 的 OpenAI Platform 组织已关联），在设置中开启 **Developer Mode**；
   - 进入 **Plugins / Apps** → 添加自定义 MCP → 连接方式选择 **Tunnel** → 选中或填入你的 `OPENAI_TUNNEL_ID`（认证选无认证，由 Tunnel 本身鉴权）并保存；
   - 在插件详情页核对工具（`get_task`、`report_task_result`、`list_pending_tasks`）与事件（`task.dispatched`），并按需将权限设为允许自动调用工具（否则后台唤醒回传 `report_task_result` 可能卡人工审批）。
   - **升级服务端后的必要操作**：若 `bridge-mcp` 更新了工具 Schema（例如新增 `claim_token` 或分页参数），请回到插件管理页点击一次 **“刷新工具”**，同步最新 `server/discover` 与 `tools/list` 定义。
2. **在私人 Dot 会话中发起订阅**：
   > 请连接我的 `dot-bridge` 插件，订阅 `task.dispatched` 事件（`queue_id` 为 `default`）。
   > 每次收到 `task.dispatched` 事件时：
   > 1. 调用 `list_pending_tasks`，从最旧任务开始逐个调用 `get_task`，仅处理 `claimed: true` 的任务；
   > 2. 仅在明确授权范围内处理任务，保管好领取令牌并在调用 `report_task_result` 时通过 `claim_token` 字段传回（不要写入正文或产出）；
   > 3. 每批处理后从 `offset: 0` 再查，直到没有可领取任务。
3. **从工作站执行端到端无副作用验收**：
   工作站无需安装第三方依赖，直接用 Python 3.9+ 运行 `cli/dot_bridge.py`：
   ```bash
   export DOT_BRIDGE_URL="http://<HOST_LAN_IP>:8766"
   export DOT_BRIDGE_TOKEN="<64-hex-token>"

   # 1. 确认订阅在线（active_subscriptions >= 1）
   python3 cli/dot_bridge.py status

   # 2. 发送一条无副作用测试单并等待 Dot 回传
   python3 cli/dot_bridge.py send \
     --title "Smoke test" \
     --instructions "请读取本任务并通过 report_task_result 回复：ok"
   python3 cli/dot_bridge.py wait <returned_task_id>
   ```
   看到 `wait` 返回 `"status": "completed"` 即确认整条双向事件唤醒与回传闭环可用。若任务返回 `needs_input`，可通过工作站 CLI 直接回复续派或取消关闭：
   ```bash
   python3 cli/dot_bridge.py reply <task_id> --reply "确认继续执行方案 B"
   # 或取消关闭：
   python3 cli/dot_bridge.py cancel <task_id> --reason "需求已取消"
   ```

## 6. 备份与恢复（D1 数据面）

- **需要保护的资产**：Docker named volume `dot-bridge-data` 中的 `/data/state.sqlite`（以及仓库外的 3 个运行密钥）。
- **敏感性提醒**：`state.sqlite` 内包含活跃订阅的 `whsec_` Webhook 签名密钥与回调地址，**所有数据库备份必须视同密钥文件管理**（`chmod 600`、加密或仅存放在受控私密目录，严禁上传公开位置）。
- **备份方式**：使用 SQLite `.backup` 在线热备或停服复制 `state.sqlite` 到受控备份目录（建议每日备份，保留最近 7 份）。
- **恢复方式**：
  1. 停止 `bridge-mcp` 容器；
  2. 将已校验可读的备份文件恢复回 `/data/state.sqlite`（保持 `bridge` 属主与 `0600` 权限）；
  3. 重启服务并检查 `/readyz`；若超过订阅 TTL，在 Dot 中重新触发一次订阅即可恢复事件通道。

## 7. 回滚

- CI 每次部署均构建 `dot-bridge:<commit-sha>` 不可变标签，并在 NAS 上保留 `latest`、当前运行镜像与最近 3 个历史 SHA 标签；部署探活失败时会自动回滚至上一健康镜像。
- 如需手动回滚，指定已知健康的 SHA 标签执行：
  ```bash
  BRIDGE_IMAGE="dot-bridge:<healthy-sha>" docker compose --env-file .env up -d --no-build
  ```
  随后验证 `/healthz` 与 `/readyz` 返回 `200`。

## 8. 完整卸载与线路清理（Teardown）

如需彻底下线整条 Dot 联动链路，建议按以下顺序从外到内逐层清理，避免残留公网入口、订阅回调或本机凭据：

1. **云端 ChatGPT / Dot 侧**：
   - 在 ChatGPT 网页端设置 → Connectors / Apps 中删除或解绑 `dot-bridge` MCP Connector，停止继续向 `/mcp` 发起订阅与续约；
   - 如不再使用，可同步吊销 OpenAI Platform 中为该桥接单独创建的 Webhook / Tunnel 凭据。
2. **公网隧道 / 反向代理侧（如曾额外配置）**：
   - 默认拓扑通过 `tunnel-client` 纯出站连接 OpenAI Secure MCP Tunnel、不向宿主机暴露 `/mcp`；如你另行配置过 Cloudflare Tunnel 或反向代理路由，删除对应公网路由与 DNS 记录，确保公网不再可达。
3. **NAS / Linux 宿主机侧**：
   - 停止并移除容器与数据卷（`-v` 会同步删除内含 `whsec_` 的 `dot-bridge-data` SQLite 卷）：
     ```bash
     docker compose --env-file .env down -v --remove-orphans
     ```
   - 删除宿主机运行目录中的 `.env`（含 `BRIDGE_DISPATCH_TOKEN` 等密钥）与历史备份，并按需清理 `dot-bridge:*` 本地 Docker 镜像；
   - 如配置过 Forgejo / GitHub Actions 部署工作流，停用或清理对应仓库 Secrets。
4. **本机工作站（CLI）侧**：
   - 删除本机入口脚本与配置文件（如 `~/.local/bin/dot-bridge` 与 `~/.config/dot-bridge/`）；本机无常驻后台守护进程。
5. **前端 / 总览面板侧（如有接入）**：
   - 在面板挂件中点击「断开」清空浏览器 `localStorage` 中的地址与 Bearer Token；如需彻底移除代码，按前端仓库说明删除挂件组件即可。
6. **仓库与文档侧**：
   - 按需归档或删除代码仓库，并清理外部协作规范 / Skill 中引用 `dot-bridge` 的派单章节。
