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
