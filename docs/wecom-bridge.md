# 企业微信智能机器人长连接桥接

`src/interfaces/wecom_bridge.py` 主动连接 `wss://openws.work.weixin.qq.com`，只需 botId + secret，不需要公网地址或内网穿透。

- 入站：企微消息 → `POST {AGENT_BASE_URL}/inbox`（`channel="wecom"`，`metadata.req_id` 为企微回调帧的 req_id）
- 出站：轮询 `GET {AGENT_BASE_URL}/outbox?channel=wecom`，用原 req_id 回复后 `POST /outbox/{id}/ack`

## 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `WECOM_BOT_ID` | 是 | 智能机器人 botId |
| `WECOM_BOT_SECRET` | 是 | 长连接 secret（不会写入日志） |
| `AGENT_BASE_URL` | 否 | living-agent 服务地址，默认 `http://127.0.0.1:8000` |
| `WECOM_WS_URL` | 否 | 默认 `wss://openws.work.weixin.qq.com` |

## 启动

桥没有独立进程入口，随主服务的 FastAPI lifespan 启动和关闭，与主服务共用同一个事件循环：

```bash
export WECOM_BOT_ID=xxx WECOM_BOT_SECRET=yyy
# 服务端口不是 8000 时同时设置 AGENT_BASE_URL，例如 http://127.0.0.1:9000
uv run uvicorn src.interfaces.api:app --host 127.0.0.1 --port 8000
```

未配置 `WECOM_BOT_ID` / `WECOM_BOT_SECRET`（或配置无效）时，启动日志会出现「未配置企微机器人，跳过启动」，主服务照常启动。关闭服务时桥任务会被取消并等待退出。

连接参数默认值对齐官方 SDK：心跳 30s、重连退避 1s→2s→4s…上限 30s、最多重连 10 次（`ConnOptions.max_reconnect_attempts=-1` 为无限）、请求超时 10s、req_id 表上限 500。这些都可通过 `ConnOptions` 注入。

## 已知限制

- 服务端 outbox 不保存 req_id，桥在进程内维护「session_id → 最近一条入站 req_id」（上限 500，满了丢最旧）。**桥重启后映射丢失**，此前会话的待发消息无法回复，会留在 outbox 里不 ack；同一会话连发多条时，回复使用该会话最新的 req_id。
- 主动消息（没有对应入站 req_id 的会话）暂不投递，因为尚未实现 `aibot_send_msg`。
- 只处理文本消息；事件回调（进入会话、卡片、反馈）与图片/语音/文件被忽略。单条回复超过 20480 字节会被截断。
- 企微明确拒收回复（响应 errcode 非 0，如 req_id 已过期）时，桥记录错误并 ack 该条，避免无限重试。
- 群聊消息默认按「已 @ 机器人」处理（`metadata.mentioned=true`），这是假设，未在协议文档中确认。
