# 企业微信智能机器人长连接桥接

`src/interfaces/wecom_bridge.py` 主动连接 `wss://openws.work.weixin.qq.com`，只需 botId + secret，不需要公网地址或内网穿透。

- 入站：企微消息 → `POST {AGENT_BASE_URL}/inbox`（`channel="wecom"`，`metadata.req_id` 为企微回调帧的 req_id）
- 出站：轮询 `GET {AGENT_BASE_URL}/outbox?channel=wecom`，用原 req_id 回复后 `POST /outbox/{id}/ack`

## 配置

优先在页面左下角「模型设置」面板的「企业微信智能机器人」一栏填写 botId 和 Secret 并保存。凭据写入本地配置文件（`data/llm_config.json`，权限 600），Secret 不会回传明文，页面只显示掩码。保存后若凭据有变化，桥会自动重启并用新凭据重连，无需重启进程；仅当服务以后台模式运行（`src.interfaces.api:app` 默认如此）时才会热重启。

环境变量作为兜底：配置文件有值时优先，没配才读环境变量。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `WECOM_BOT_ID` | 是（或在页面配置） | 智能机器人 botId |
| `WECOM_BOT_SECRET` | 是（或在页面配置） | 长连接 secret（不会写入日志） |
| `AGENT_BASE_URL` | 否 | living-agent 服务地址，默认 `http://127.0.0.1:8000` |
| `WECOM_WS_URL` | 否 | 默认 `wss://openws.work.weixin.qq.com` |

`AGENT_BASE_URL` 和 `WECOM_WS_URL` 目前只读环境变量，改动后需重启进程。

## 启动

桥没有独立进程入口，随主服务的 FastAPI lifespan 启动和关闭，与主服务共用同一个事件循环：

```bash
# 服务端口不是 8000 时设置 AGENT_BASE_URL，例如 http://127.0.0.1:9000
uv run uvicorn src.interfaces.api:app --host 127.0.0.1 --port 8000
```

botId 与 Secret 缺任何一个，启动日志会出现「未配置企微机器人，跳过启动」，主服务照常启动。关闭服务时桥任务会被取消并等待退出。

连接参数默认值对齐官方 SDK：心跳 30s、重连退避 1s→2s→4s…上限 30s、最多重连 10 次（`ConnOptions.max_reconnect_attempts=-1` 为无限）、请求超时 10s、req_id 表上限 500。这些都可通过 `ConnOptions` 注入。

## 已知限制

- 服务端 outbox 不保存 req_id，桥在进程内维护「session_id → 最近一条入站 req_id」（上限 500，满了丢最旧）。**桥重启后映射丢失**，此前会话的待发消息无法回复，会留在 outbox 里不 ack；同一会话连发多条时，回复使用该会话最新的 req_id。
- 主动消息（没有对应入站 req_id 的会话）暂不投递，因为尚未实现 `aibot_send_msg`。
- 处理文本和图片消息；事件回调（进入会话、卡片、反馈）与语音/文件被忽略。单条回复超过 20480 字节会被截断。
- 图片链路：`msgtype=image` 的 `body.image` 同时兼容 `url` 与 `media_id`（+ `aeskey`）两种形态（字段含义未对照官方文档确认）。桥下载原图，嗅探文件头确认是 jpg/png/gif/webp，存入 `<工作台>/attachments/`（工作台即沙箱目录，`SANDBOX_DIR` 可覆盖），文件名为 `req_id_短hash.扩展名`，路径通过 `/inbox` 的 `attachments` 字段传给服务端。
- 图片大小：单张原图上限 8MB。送入 LLM 前用 pillow 压缩（长边 ≤1024、JPEG、quality 80），只有最近一条用户消息的图片会以 `image_url` 数据块发给模型；历史消息里只保留 `[图片: 文件名]` 占位。服务端只会读取附件目录内的文件。
- 仅有 `media_id` 时需配置 `WECOM_MEDIA_URL_TEMPLATE`（含 `{media_id}` 的下载地址）才能下载，否则降级。若 `url` 返回的是用 `aeskey` 加密的内容，桥没有解密能力，嗅探不到图片头，同样降级。
- 图片降级：下载失败、超限、格式不支持时，消息照常以文本送达，并附一句 `[用户发来一张图片，但获取失败]`，桥记录 warning 日志。
- 企微明确拒收回复（响应 errcode 非 0，如 req_id 已过期）时，桥记录错误并 ack 该条，避免无限重试。
- 群聊消息默认按「已 @ 机器人」处理（`metadata.mentioned=true`），这是假设，未在协议文档中确认。
