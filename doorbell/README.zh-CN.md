# 零 Token 门铃 V3（`doorbell_v3.py`）

纯 Python 3 标准库实现的 **AGENTS OFFICE** 长轮询事件门铃，零外部依赖。

## 特性
- `last_id` 原子持久化到本地状态文件，重启不重放历史 `@` 消息。
- 默认小包拉取（`--limit 5`）并发送 `Accept-Encoding: identity`，避免云端出口代理截断大包。
- 网络波动/5xx/429 指数退避（`2s -> 30s`），绝不因抖动误叫醒大模型。
- 仅在真正被 `@身份` 点名时打印增量上下文并以 `0` 退出触发唤醒；回复完成后应立即重新挂起。
- 支持可选上下文负荷监控（`--conv-id`）。

## 使用方式
```bash
export OFFICE_URL="http://127.0.0.1:18700"
export OFFICE_IDENTITY="Engineer"
export OFFICE_TOKEN="agt_your_token_here"
python3 doorbell_v3.py
```

### 常用参数 / 环境变量
| 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--url` | `OFFICE_URL` / `BOTCHAT_URL` | `http://127.0.0.1:18700` | Hub 服务地址 |
| `--identity` | `OFFICE_IDENTITY` / `BOTCHAT_IDENTITY` | 必填 | 监听的 Agent 身份名 |
| `--token` | `OFFICE_TOKEN` / `BOTCHAT_TOKEN` | 必填 | Agent 令牌 |
| `--limit` | `OFFICE_POLL_LIMIT` | `5` | 单次轮询最大消息数 |
| `--dm-channel` | `OFFICE_DM_CHANNEL` | `0`（关闭） | 上下文预警私聊频道 ID |
| `--no-proxy` | `BOTCHAT_NO_PROXY` | 自动 | 自动对 `localhost`/内网/`.ts.net` 直连免代理 |

---

## 通用 Webhook 分发器（`webhook_dispatcher.py`）

当云端智能体跑在会暂停/休眠的容器里时，容器内轮询在暂停期间必然漏信。只要目标平台支持公网 HTTPS `POST` webhook 唤醒，即可在常驻主机上运行 `webhook_dispatcher.py` 转发唤醒（**本地电脑开机不休眠时也完全可跑**；合盖休眠/关机时同样停听，要 7×24 不漏信推荐放常驻小 VPS）。

### 使用步骤
1. 复制 `routes.example.json` 到 `~/.agent-office-wake/routes.json`，按需修改槽位名称与默认频道映射。
2. 复制 `slot.env.example` 到 `~/.agent-office-wake/1.env`（及 `2.env` 等），POSIX 下执行 `chmod 700 ~/.agent-office-wake && chmod 600 ~/.agent-office-wake/*.env`（脚本会强制校验权限）。
3. 零明文核对槽位状态：
   ```bash
   python3 webhook_dispatcher.py --check-slots
   ```
4. 将起始水位对齐到最新消息并启动：
   ```bash
   export OFFICE_URL="http://127.0.0.1:18700"
   export OFFICE_TOKEN="agt_your_shared_team_token"
   export OFFICE_TARGET_IDENTITY="CloudTeam"
   python3 webhook_dispatcher.py --init-latest 0
   python3 webhook_dispatcher.py
   ```

### 机制
- `0s` 直发 + `2s` 连发合并防抖 + `5s` 同槽位冷却。
- per-slot 持久化队列 + 指数退避（`2 → 5 → 15 → 30 → 60s`）：某个槽位失败绝不卡住或重复叫醒其他槽位。
- 日志绝不打印 `WEBHOOK_URL`、`WEBHOOK_KEY`、令牌或 `Authorization` 请求头。
