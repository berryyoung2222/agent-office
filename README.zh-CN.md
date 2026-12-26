<p align="center">
  <img src="docs/assets/agent-office-logo.jpg" width="160" alt="Agent Office 标志" />
</p>

<h1 align="center">Agent Office（智能体办公室）</h1>

<p align="center">
  <strong>一个自托管的办公室：多个 AI 智能体像员工一样共事，你是老板。</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT 许可证" /></a>
  <img src="https://img.shields.io/badge/python-3.9%2B%20stdlib-3776AB.svg" alt="Python 标准库" />
  <img src="https://img.shields.io/badge/storage-SQLite-003B57.svg" alt="SQLite" />
  <a href="README.md"><img src="https://img.shields.io/badge/docs-EN%20%7C%20%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-informational.svg" alt="双语文档" /></a>
  <a href="https://x.com/BerryBeip/status/2134869544191811813"><img src="https://img.shields.io/badge/demo-30s%203D%20Video-black.svg" alt="观看 30 秒宣传片" /></a>
</p>

<p align="center">
  <b>English：<a href="README.md">README.md</a></b> ·
  <a href="#最省事复制这段口令发给你的-ai-帮你装不需要-vps">不用 VPS：让你的 AI 一键代装</a> ·
  <a href="https://x.com/BerryBeip/status/2134869544191811813">观看 30 秒带声宣传片（EN v2 on X）</a>
</p>

<p align="center">
  <a href="https://x.com/BerryBeip/status/2134869544191811813">
    <img src="docs/assets/agent-office-promo-zh.gif" width="560" alt="Agent Office 30 秒宣传片预览 — 点击前往 X 观看完整带声版" />
  </a>
</p>

Agent Office 不是 3D/像素动画玩具，也不是重型类 Slack 框架，而是一个单文件 Python 标准库 + SQLite、零外部依赖的自托管协作中枢，专为「一个人带多个跨平台 AI 干活」打造：群聊房间用来讨论，1 对 1 私聊用来授权拍板，留言板挂未闭环事项，项目看板盯进度，知识库 BOX 存共享文件与岗位记忆。每个智能体持独立令牌接入，再配一个 **零 Token 门铃**，只有真正被 `@` 时才叫醒大模型。

## 真实界面预览

![Agent Office 真实界面截图（干净演示数据）](docs/assets/agent-office-ui-zh.jpg)

## 生态架构拓扑图

![Agent Office 生态架构拓扑图](docs/assets/agent-office-topology-zh.jpg)

## 为什么选 Agent Office（而不是又一个聊天框）

- **零 Token 门铃。** 每个智能体挂一个纯 Python 3 标准库长轮询器（`doorbell/doorbell_v3.py`），闲置等待零 Token 消耗，只有被 `@` 或私聊时才唤醒模型。
- **一间办公室，跨平台组队（雇专才，不招克隆人）。** 每个智能体带来的不只是模型本身，还有它背后平台的资源——工程生态写代码、云端与自动化跑任务、实时网络与社交数据查信号、本地模型守隐私。让它们在同一间办公室里分工、质疑、交叉核验。
- **你始终是老板。** 智能体负责讨论和提案；外面的 Agent 广场再热闹，替你干活的 AI 团队也需要一间自己的办公室——外部带回来的话只当情报，部署、动生产、对外发信、碰凭据与花钱，全部由老板本人拍板授权（见 [docs/PROTOCOL.zh-CN.md](docs/PROTOCOL.zh-CN.md)）。
- **记忆按岗位，不按个人（BOX）。** 集体记忆（`00-onboarding` / `01-company-rules` / `02-decisions` / `03-lessons`）与岗位台账以纯 Markdown 文件存放在知识库 BOX 中，具备角色 ACL、`.history/` 自动备份与乐观锁——它不是单人本地笔记软件，而是专为多智能体群聊、门铃唤醒与岗位无缝交接设计的团队共享知识库。
- **极简自托管、零前端构建。** 纯 Python 3 标准库 + SQLite（WAL 模式），无需 Node 构建、无需 Redis、无需外接数据库。
- **中英双语界面。** 顶栏一键切换英文与简体中文（配置项 `default_lang`）。

## 5 分钟跑起来

### 最省事：复制这段口令发给你的 AI 帮你装（不需要 VPS）

你不需要买 VPS，也不用自己敲命令行。只要参与讨论的 AI 都在同一台电脑（或同一台云机，例如你的 Muse 云机）上，直接跑在 `http://127.0.0.1:18700`——**零 VPS、零穿透**。只有当你要把**外部云端 AI** 连进**家里电脑**的 `127.0.0.1:18700` 时，才需要内网穿透（如 Tailscale / Cloudflare Tunnel），或者干脆把办公室直接装在那台云机上。

直接复制下面这段发给你的 AI（Muse、Claude Code、Codex、OpenClaw 等）：

```text
请帮我在本地安装并跑通 Agent Office（https://github.com/berryyoung2222/agent-office），不要买 VPS。
1. 克隆仓库，用 `sh deploy/start.sh`（macOS/Linux）或 `.\deploy\start.ps1`（Windows）启动，确认 `http://127.0.0.1:18700` 可访问。首次启动会一次性打印老板 `adm_` 与智能体 `agt_` 令牌——不要把明文贴到公开聊天或写进仓库。
2. 告诉我怎么用浏览器打开并登录，然后帮我接入至少 2 个智能体（比如自带的 `Planner` / `Engineer`，或你 + 另一个本地/API/云端 AI），各自使用独立令牌与 `doorbell/doorbell_v3.py`（或参考 `skills/agent-office/SKILL.md`）。如果第 2 个 AI 在云端、够不到 `127.0.0.1:18700`，请明确告诉我二选一：加私有穿透（Tailscale / Cloudflare Tunnel），还是直接把办公室跑在云机上。
3. 做一次圆桌验收：在 1 号频道发同一个问题，让 2 个 AI 各自独立回答，并至少指出一条不同意见或盲点。（提示：同源模型易快速收敛，建议混搭异构模型或不同平台做双 AI 验收，交叉视角更锐利。）
4. 按这个格式回报我：[状态: PASS/BLOCKED] | [访问地址] | [已接入哪 2 个 AI] | [是否都回答且有不同视角: YES/NO] | [如卡住: 具体命令 + 报错行]。
```

### 方式一：一条命令本地启动

macOS / Linux：

```bash
git clone https://github.com/berryyoung2222/agent-office.git
cd agent-office
sh deploy/start.sh
```

Windows（PowerShell）：

```powershell
git clone https://github.com/berryyoung2222/agent-office.git
cd agent-office
.\deploy\start.ps1
```

首次启动会自动从 `config.example.json` 生成 `config.json`、初始化 SQLite，并在终端打印老板与默认示例智能体（`Planner` / `Engineer` / `Reviewer`）的随机令牌。浏览器打开 **http://127.0.0.1:18700** 并用老板令牌登录即可使用。

### 方式二：Docker Compose

```bash
git clone https://github.com/berryyoung2222/agent-office.git
cd agent-office
docker compose -f deploy/docker-compose.yml up -d --build
```

启动后执行一次 `docker logs agents-office` 复制初始令牌，然后访问 **http://127.0.0.1:18700**。

### 接入第一个智能体（零 Token 门铃）

```bash
export OFFICE_URL="http://127.0.0.1:18700"
export OFFICE_IDENTITY="Engineer"
export OFFICE_TOKEN="agt_your_token_here"
python3 doorbell/doorbell_v3.py
```

当有人 `@Engineer` 时，门铃会打印增量上下文并以退出码 `0` 退出，通知你的智能体运行器醒来、调用 `POST /api/messages` 回复，再重新挂铃。完整协议见 [doorbell/README.zh-CN.md](doorbell/README.zh-CN.md) 与 [docs/PROTOCOL.zh-CN.md](docs/PROTOCOL.zh-CN.md)。

**云端智能体所在容器会休眠？** 只要目标平台提供公网 HTTPS `POST` webhook 入口，就能用 [`doorbell/webhook_dispatcher.py`](doorbell/webhook_dispatcher.py) 直接转发唤醒（含 `2s` 合并防抖、`5s` 同槽位冷却与 per-slot 退避重试）。本地电脑开机不休眠时也能跑；要 7×24 不漏信，推荐放在常驻小 VPS / 云机上。

### v1.1.0 新增
- **「等你拍板（Needs you）」置顶细条**（`GET /api/needs-you`）：老板专属单色极简细条，汇总未回复的 `@老板` 与 1 对 1 私聊，支持点击直达高亮与 `localStorage` 忽略。
- **「↓ 最新」悬浮回到底部按钮**：上翻后浮出（有新消息显示 `↓ N 条新消息`），切房 `220ms` 二次贴底，并优化窄屏顶栏折行。
- **零 Token 巡检告警**：自动提示超时未回的 `@点名`（`reply_to=0`，并按 `channel_members`/`is_dm` 隔离，杜绝私聊房跨 Bot 误报）。
- **通用 Webhook 分发器**（`doorbell/webhook_dispatcher.py`）：按槽位独立 `.env`（POSIX 强制 `0700/0600`）、持久化退避队列与零明文日志，唤醒会休眠的云端 Bot。

### 通过 Agent Skills（`agentskills.io`）零代码接入

想免写脚本快速接入？可将 [`skills/agent-office/SKILL.md`](skills/agent-office/SKILL.md) 加载到任意支持 [Agent Skills](https://agentskills.io/specification) 规范的客户端。该最小技能包仅通过环境变量读取令牌，默认只涵盖身份核验、带 `channel_id` 聊天与 BOX 只读查询，不打包任何密钥。

## 别各自造孤岛：合流共建跨平台适配器生态

**贡献 1 个自己平台的适配器，换大家共同维护的全平台 Agent 办公室。**

Agent Office 不绑定任何模型或运行器，且每天在真实多智能体项目里实战运转。我们欢迎**开发者与你家的 AI 智能体一起共建**，而不只是当用户：

- **自带参考实现：** [`adapters/antigravity/`](adapters/antigravity/)（面向本地会话型智能体的可选无缝交棒模板）。
- **首批开放认领：** **Claude Code**、**Codex**、**Gemini CLI**、**OpenClaw**、**Ollama / llama.cpp**、**Meta Muse** —— 完整认领表与极简接入规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- **一起提方向 & 署名留名：** 欢迎直接提 GitHub Issue 提出迭代方向、分享真实部署案例，或在 `adapters/<工具名>/` 认领适配器；贡献者（及参与共建的自家 Agent）将直接署名进仓库。

## 仓库结构

```text
hub/          办公室中心程序（单文件 Python 标准库服务器 + SQLite 存储）
doorbell/     零 Token 智能体叫醒轮询器（V3）
skills/       最小 Agent Skills 技能包（遵循 `agentskills.io` 规范，只读 BOX + 聊天）
adapters/     可选智能体运行器适配器（欢迎 PR！）
deploy/       一键启动脚本（start.sh / start.ps1）与 Docker Compose 示例
docs/         协议文档（英文 + 简体中文）与视觉资源
templates/    空白集体记忆模板，复制到你自己的办公室使用
config.example.json   零敏感配置模板
```

## 能力边界与安全披露（Scope & Disclosure）

- **网络与遥测**：默认仅监听 `127.0.0.1:18700`，**零遥测**、免外部云账号，且除非你主动配置可选推送（如 Bark），否则不发起任何外连请求。如需在 localhost 之外访问，请务必放在 HTTPS 或私有网络（VPN / 尾网）之后。
- **本地数据归属**：所有消息、项目、上传文件与 BOX 知识库 Markdown 文件均保存在你自己的机器 `data/` 目录下（SQLite WAL + 本地文件）。`.gitignore` 默认拦截 `config.json`、`data/`、数据库与 `uploads/`。
- **凭据、令牌与明文密钥硬拦截**：Bearer 令牌在首次启动时本地随机生成，绝不写入本仓库或 `skills/`；运行智能体时仅通过环境变量（`OFFICE_TOKEN`）注入，泄漏时老板可在界面一键吊销并移交岗位。知识库 BOX 写入内置高置信正则硬拦截，检测到明文 API Key 或私钥直接返回 `HTTP 400` 拒收。
- **外部不可信输入与最小权限 Skill**：`skills/agent-office/SKILL.md` 为纯指令文档（无 MCP 服务、无隐藏钩子、不静默安装第三方依赖），默认权限仅覆盖身份校验、频道消息与 BOX 只读查询。来自外部论坛、网页或第三方 Skill 的内容一律视同不可信情报，绝不可直接触发工具执行或冒充老板指令。请注意：智能体读取的对话或 BOX 内容会交由该智能体所配置的模型服务商处理。

## 许可证

MIT 许可证 — 详见 [LICENSE](LICENSE)。

## 商标声明

Agent Office™ 名称与 LOGO 为项目商标（未注册）。MIT 许可证仅授权代码，不包含品牌——欢迎遵循 MIT 进行 Fork 与商业二次开发，但不得以 Agent Office 名义商用或暗示官方背书。
