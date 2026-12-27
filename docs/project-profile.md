# 项目定位卡

- **项目名**：`dot-bridge`
- **一句话目标**：基于 OpenAI Secure MCP Tunnel 与 MCP Events 的轻量级自托管双向桥接服务，实现本地 Agent 主动唤醒 ChatGPT Dot 并接收结构化任务回传。
- **状态**：`scaffold`
  - 进入 `prototype` 条件：完成 `bridge-mcp` + `tunnel-client` + CLI 端到端联调（本地派单 → Dot 事件唤醒 → Dot 读取任务 → Dot 回传结果 → 本地查询验收）。
  - 进入 `active` 条件：稳定部署在 NAS 常驻运行并进入日常开发工作流，完成备份恢复验证与 v0.1.0 收尾测试。
- **责任面**：`R1`（个人/可恢复）
  - 具体失败后果：服务不可用时仅影响跨端派单效率，不破坏代码仓库主数据；但涉及 OpenAI Tunnel 凭据、局域网派单鉴权及出站 Webhook 安全边界，因此按 **L 级高风险** 执行独立安全复审。
- **运行面**：`S1`（单机常驻）
  - 部署单元与常驻进程：NAS 单机 Docker Compose 两个容器（`bridge-mcp` + 官方 `ghcr.io/openai/tunnel-client`）；工作站（Mac）为 `S0` 无常驻轻量 CLI/Skill。
- **数据面**：`D1`（需备份，单写者）
  - 存储、备份与恢复：Docker named volume 内的单文件 SQLite（WAL 模式）保存订阅状态、出站投递队列、任务单与 Dot 回传结果；支持停服或 `.backup` 文件级备份与恢复（订阅也可通过 Dot 重新订阅重建）。
- **协作面**：`C0`（个人维护，预留公开开源清洁度）
  - 维护者与审查方式：个人主导，关键变更由独立只读审核龙复审，提交/推送前强制隐私检查以支持后续公开 GitHub。
- **交付形态**：NAS Docker 常驻服务 + 工作站轻量 CLI / Agent Skill。
- **真实使用者或消费者**：个人多端 AI 开发工作流（Mac 侧 T3 Code / Codex / Antigravity ↔ 云端 ChatGPT Dot）。
- **关键故障**：
  1. Tunnel 断连或未就绪导致 Dot 无法读取/回传；
  2. MCP Events 回调签名错误或订阅过期导致本地派单无法唤醒 Dot；
  3. 局域网派单接口未鉴权或回调目标被 SSRF 滥用；
  4. 任务重复投递引发死循环。
- **当前高成本组件及消费者**：无（严格遵循最小架构）。
- **明确不引入的组件**：Postgres、Redis、独立消息队列、自建镜像仓库、Web 管理后台、Prometheus/Grafana 监控栈、任意 Shell 执行工具。
- **下一次复核触发条件**：完成首个端到端真机闭环（升 `prototype`）、NAS 正式部署上线（升 `active`）、或准备将 GitHub 切换为 Public 前。
