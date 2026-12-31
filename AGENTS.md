# AGENTS.md — `living-agent` 项目约束

## 技术栈与现状

- **运行与工具链**：Python 3.11+，依赖与命令统一通过 `uv run ...` 执行。
- **当前依赖**：`sqlmodel` + 本地 SQLite、`openai`（兼容协议 LLM/Embeddings）、`fastapi` + `uvicorn`（无 PostgreSQL / `pgvector` / PydanticAI）。
- **当前范围**：已落地杏仁核单例表（`emotion_states`）、海马体总结表（`memories`，含 JSON 向量字段与余弦相似度召回）、短期对话表（`messages`）、统一发件箱表（`outbox_messages`）、OpenAI 兼容客户端（`embed()` / `think()` / `compress()`）、`LivingAgentService`（统一 `think()` + `consolidate_memories()` + `get_status()`）、`MindLoop` 单一意识流（渠道初筛 + 防抖合批 + 优先级串行消费 + 零成本心跳 + 睡眠整理）与 FastAPI 接口（`/inbox`、`/think`、`/consolidate`、`/outbox`、`/ws`、`/status`）。

## 5 层单向依赖

`interfaces → services → agent & storage → domain`

- `src/domain/`：领域与 SQLModel 表模型；禁止依赖其他业务层、数据库会话或 Web 框架。
- `src/storage/`：数据库引擎、会话与 Repository；只负责持久化读写，不承载业务编排或 Agent 逻辑。
- `src/agent/`：预留给后续 Agent 模型、提示词与工具集；不得依赖 `interfaces/`。
- `src/services/`：预留给后续情绪闭环与业务编排；不得依赖 `interfaces/`。
- `src/interfaces/`：预留给后续 CLI / Web 入口；保持薄层。

## 数据建模约束

- 杏仁核保留 1 张全局单例表：`emotion_states`（`id=1`，存生命体自身的 `valence`、`arousal`、`mood_baseline`、`last_reason`、`updated_at`）。
- 海马体保留 1 张统一表：`memories`（存事件/行动/感知总结文档、`tags`、`emotion_deltas`、`embedding`、`retention`、`half_life_days`、`recall_count`、`emphasis_count`、时间戳）；低留存且未被多次强调的记忆支持多轮渐进缩短，缩至 `<= 20` 字残影后停止缩短、永不硬删。
- 短期工作记忆表：`messages`（存 `session_id`、`role`、`content`、`created_at`），多渠道入站按 `channel:session_id` 隔离，`think()` 仅加载最近 N 轮进 Prompt。
- 统一发件箱表：`outbox_messages`（存 `channel`、`session_id`、`content`、`is_proactive`、`delivered`、时间戳），支持原渠道回复、跨渠道主动触达与 WebSocket 实时推送。
- `DATABASE_URL` 未设置时默认使用本地 `data/amygdala.db`（文件库启用 WAL + `busy_timeout=5000`）。

## 验证命令

- **单元测试与 SQLite 集成测试**：`uv run python -m unittest discover -s tests -v`
- **静态类型检查（mypy 非 strict 基线，仅检查 `src/`）**：`scripts/typecheck.sh`（等价于 `uv run mypy`）；代码改动后须保持零报错。
- **一键自我体检**：`uv run python scripts/selfcheck.py`（一条命令跑完单测 + 类型检查 + 状态汇总）。
