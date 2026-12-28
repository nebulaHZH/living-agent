# living-agent

一个以「杏仁核（全局情绪体征）+ 海马体（记忆总结与遗忘缩短）」为核心的极简常驻生命体原型。

当前已落地 5 层 Agent 架构与本地 SQLite 版闭环原型（杏仁核 + 海马体向量召回 + 短期消息 + FastAPI HTTP 入口）。

## 目录结构

```text
living-agent/
├── src/
│   ├── domain/          # 领域与 SQLModel 表模型（EmotionState, Memory, Message, OutboxMessage, IncomingEvent）
│   ├── storage/         # SQLite 引擎/WAL/建表（db.py）与 Repository（amygdala.py, hippocampus.py, message.py, outbox.py）
│   ├── agent/           # OpenAI 兼容 LLM/Embedding 客户端与工具循环（llm.py）
│   ├── services/        # 情绪记忆闭环（living.py）与单一意识流调度/心跳（mind.py）
│   └── interfaces/      # FastAPI 薄层入口与 WebSocket 推送（api.py）
├── tests/               # 领域逻辑、SQLite 存储与离线闭环/API 测试
├── AGENTS.md
└── pyproject.toml
```

单向依赖：`interfaces → services → agent & storage → domain`。

## 当前数据表

- `emotion_states`（杏仁核，全局单例 `id=1`）：生命体自身的当下情绪体征（`valence`、`arousal`）、长期心境基线（`mood_baseline`）与最近波动归因（`last_reason`），支持分维度指数衰减（`valence` 12h / `arousal` 2h）与冲击夹紧。
- `memories`（海马体，统一记忆库）：事件/行动/感知总结文档（`topic`、`summary`、`tags`、`emotion_deltas`、`embedding`），支持留存度指数衰减、余弦相似度召回、按留存度缩放情绪冲击、回忆/强调强化，以及多轮渐进缩短（缩至 ≤20 字残影后停止缩短、永不硬删）。
- `messages`（短期工作记忆）：持久化会话消息（`session_id`、`role`、`content`、`created_at`），多渠道入站按 `channel:session_id` 隔离，仅取最近 N 轮进 Prompt。
- `outbox_messages`（统一发件箱）：持久化待发送/已送达消息（`channel`、`session_id`、`content`、`is_proactive`、`delivered`），支持原渠道回复、跨渠道主动触达与确认幂等。

默认数据库路径为 `data/amygdala.db`（可通过环境变量 `DATABASE_URL` 覆盖，文件库启用 SQLite WAL 与 `busy_timeout=5000`）。

## 环境变量

- `OPENAI_API_KEY`：OpenAI 兼容 API Key（`/status` 无需配置）
- `OPENAI_BASE_URL`（可选）：自定义兼容接口地址（如 DeepSeek、Qwen、Ollama、OneAPI）
- `OPENAI_MODEL`（可选，默认 `gpt-4o-mini`）
- `OPENAI_EMBEDDING_MODEL`（可选，默认 `text-embedding-3-small`）
- `DATABASE_URL`（可选，默认 `sqlite:///data/amygdala.db`）
- `ENABLE_SANDBOX`（可选，默认 `1`；设为 `0` 关闭默认 Docker 沙箱工具）
- `SANDBOX_DIR`（可选，默认 `data/sandbox`，挂载到容器 `/workspace`）
- `SANDBOX_CONTAINER`（可选，默认 `living-agent-sandbox`）
- `SANDBOX_IMAGE`（可选，默认 `python:3.11-slim`）
- `WORKER_ALLOWED_DIRS`（可选，逗号分隔白名单目录；默认仅 `data/sandbox`）

## 可选：构建含 pandas/openpyxl 的沙箱镜像

```bash
docker build -f Dockerfile.sandbox -t living-agent-sandbox:data .
export SANDBOX_IMAGE=living-agent-sandbox:data
```

## 快速开始

```bash
uv sync
uv run python -m unittest discover -s tests -v
uv run uvicorn src.interfaces.api:app --reload
```

启动后直接打开浏览器访问 `http://127.0.0.1:8000` 即可使用内置单页 Web 对话台（多会话切换、普通对话/外部事件输入、实时杏仁核/海马体面板、沙箱文件拖放上传与下载）。后台 `SandboxWatcher` 会自动监听 `data/sandbox/` 的外部新增/修改文件并唤醒 Agent（自动抑制 Agent 自写文件）。

核心接口：
- 对话台与历史：`GET /`、`GET /sessions`、`GET /messages`
- 统一入站与内省：`POST /inbox`（初筛 + 防抖合批 + 串行意识流，支持 `wait=true`）、`POST /think`、`POST /consolidate`、`GET /status`
- 出站投递与推送：`GET /outbox`、`POST /outbox/{id}/ack`、`WS /ws`
- 沙箱文件收发：`GET /sandbox/files`、`POST /sandbox/upload?path=...`、`GET /sandbox/download?path=...`
- 异步 Agent 委派与审批：`GET /jobs`、`POST /jobs/{id}/approve`、`POST /jobs/{id}/reject`（`claude -p` / `codex exec`，完成后结果自动回流 `/inbox`）

## 后续演进

- 接入微信 / QQ / 邮箱适配器（标准化为 `POST /inbox` 并消费 `outbox_messages`）
- 按需向 `MindLoop(external_tools=...)` 注入受控的外部工具（代码、浏览器等）并配置沙箱权限
