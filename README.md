# living-agent

一个以「杏仁核（全局情绪体征）+ 海马体（记忆总结与遗忘缩短）+ 连续意识流」为核心的常驻数字生命体原型，支持桌面端常驻、主动发消息、本地项目只读感知与隔离 Git Worktree 改代码。

## 运行效果

**主动记挂与按时追问**（前瞻定时唤醒 + 内心独白时间线 + 好奇心追踪）：

![主动发消息与内心独白](docs/images/proactive-demo.jpg)

**自然多气泡对话与实时意识流**（杏仁核情绪体征 + 多气泡延迟连发 + 本地代码仓库感知）：

![多气泡对话与杏仁核情绪状态](docs/images/consciousness-demo.jpg)

## 核心能力

- **杏仁核与海马体闭环**：全局情绪体征（`valence` / `arousal` / `energy` / `irritation` / `focus`）随时间向心境基线指数衰减；海马体统一存储总结文档、余弦相似度向量召回、按留存度缩放情绪冲击，以及低留存记忆多轮渐进缩短（缩至 ≤20 字残影、永不硬删）。
- **连续意识流与主动发声**：单一串行意识流调度（渠道初筛 + 防抖合批 + 零成本心跳），支持聊后 15 分钟回味、前瞻定时提醒、白天仿生随机起念、沙箱文件变动感知与每日睡眠整理，受防刷屏冷却与夜间静默约束。
- **脑嘴拆分与多气泡表达**：脑（`think()`）负责工具调用、记忆更新与意图决策（可选单独配置 `brain_model`）；嘴（`speak()`）负责纯文本自然口语生成，支持按空行拆成 1~3 条气泡延迟连发。
- **人格热加载与内心独白**：`data/persona.md` 每轮热读取，界面可直接编辑；右侧面板实时展示内心独白时间线与此刻惦记的好奇心。
- **本地项目只读 + Git Worktree 隔离改代码**：页面设置白名单项目目录后，Agent 可直接只读查看代码与 Git 状态；改代码时自动在独立 `agent/job-<id>` 分支与 `.living-agent-worktrees/` 中派发 `claude` / `codex` 隔离执行，不碰宿主工作区，改完后在任务面板由人工一键「批准合并」或「丢弃清理」。
- **联网查资料与联网沙箱**：内置纯标准库 `web_search`（Bing RSS + DuckDuckGo 降级）、`hn_search`（Hacker News Algolia 技术帖搜索，技术类检索优先；Bing 源可能返回无关结果）与 `web_fetch`（提取网页正文，含初始 URL 与重定向跳数 SSRF 校验）；Docker 沙箱默认启用 `bridge` 联网以便自主查文档与跑脚本（如需严格断网隔离，可设 `SANDBOX_NETWORK=none`）。
- **桌面端常驻与系统通知**：内置 macOS / Windows 桌面端（`src.interfaces.desktop`），支持 WebSocket 实时推送、后台常驻与非前台系统弹窗通知。

## 目录结构

```text
living-agent/
├── src/
│   ├── domain/          # 领域与 SQLModel 表模型（EmotionState, Memory, Message, OutboxMessage, WorkerJob, IncomingEvent）
│   ├── storage/         # SQLite 引擎/WAL/自动幂等迁移（db.py）与 Repository
│   ├── agent/           # OpenAI 兼容客户端（llm.py）、人格与意识流（persona.py）、Docker 沙箱（sandbox.py）、本地项目只读工具（project_reader.py）、联网搜索与抓取（web_tools.py）
│   ├── services/        # 情绪记忆闭环（living.py）、单一意识流调度（mind.py）、沙箱监听（watcher.py）、Worktree 派活引擎（worker.py）
│   └── interfaces/      # FastAPI 入口（api.py）、单页对话台（static/index.html）、桌面端常驻 App（desktop.py）
├── scripts/             # 20 场景拟人度对比评测脚本（eval_humanlike.py）
├── tests/               # 领域逻辑、SQLite 存储、Worktree 隔离与离线闭环/API 测试
├── docs/                # 设计文档与运行截图
├── AGENTS.md
└── pyproject.toml
```

单向依赖：`interfaces → services → agent & storage → domain`。

## 快速开始

```bash
uv sync
uv run python -m unittest discover -s tests -v

# 方式一：仅启动 Web 服务（默认 http://127.0.0.1:8000）
uv run uvicorn src.interfaces.api:app --host 127.0.0.1 --port 8000

# 方式二：启动桌面端常驻 App（内置窗口与系统通知）
uv run python -m src.interfaces.desktop
```

启动后无需先配环境变量，直接点左下角 **「模型设置」** 即可完成全部配置并热生效：
- 对话模型（主模型 / 可选决策模型）、Base URL、API Key（兼容 OpenAI / DeepSeek / Qwen / Ollama / OneAPI）
- 独立向量模型、向量 Base URL 与向量 API Key（如硅基流动 `BAAI/bge-m3`）
- 允许访问的本地项目目录（每行一个路径，热生效并同时约束只读工具与 Worktree 改代码白名单）

## 可选：构建含数据分析依赖的 Docker 沙箱镜像

```bash
docker build -f Dockerfile.sandbox -t living-agent-sandbox:data .
SANDBOX_IMAGE=living-agent-sandbox:data uv run uvicorn src.interfaces.api:app --host 127.0.0.1 --port 8000
```

## 环境变量（均可选，优先读取页面配置）

- `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` / `OPENAI_BRAIN_MODEL`
- `OPENAI_EMBEDDING_API_KEY` / `OPENAI_EMBEDDING_BASE_URL` / `OPENAI_EMBEDDING_MODEL`
- `DATABASE_URL`（默认 `sqlite:///data/amygdala.db`，启用 WAL 与 `busy_timeout=5000`）
- `ENABLE_SANDBOX`（默认 `1`；设为 `0` 关闭 Docker 沙箱）
- `SANDBOX_DIR`（默认 `data/sandbox`）、`SANDBOX_CONTAINER`、`SANDBOX_IMAGE`
- `SANDBOX_NETWORK`（默认 `bridge` 方便容器直接联网；设为 `none` 可切换为严格断网隔离，模式变更时自动重建容器，`/workspace` 数据保留）
- `SANDBOX_PROXY`（可选，如 `http://host.docker.internal:12450`，向沙箱容器注入 `HTTP_PROXY`/`HTTPS_PROXY`）
- `WORKER_ALLOWED_DIRS`（逗号分隔白名单目录，页面未配置时生效）

## 可选：企业微信智能机器人长连接桥

在「模型设置」面板的「企业微信智能机器人」一栏填写 botId / Secret 保存即可（保存后桥自动重启生效），也可用环境变量 `WECOM_BOT_ID`、`WECOM_BOT_SECRET` 兜底；未配置则跳过启动。详见 [docs/wecom-bridge.md](docs/wecom-bridge.md)。

## 核心接口

- 对话台与历史：`GET /`、`GET /sessions`、`GET /messages`
- 统一入站与内省：`POST /inbox`、`POST /think`、`POST /consolidate`、`GET /status`
- 出站投递与推送：`GET /outbox`、`POST /outbox/{id}/ack`、`WS /ws`
- 页面设置与人格：`GET/POST /settings`、`GET/POST /persona`
- 沙箱文件收发：`GET /sandbox/files`、`POST /sandbox/upload?path=...`、`GET /sandbox/download?path=...`
- 隔离改代码与合并审批：`GET /jobs`、`POST /jobs/{id}/merge`、`POST /jobs/{id}/discard`、`POST /jobs/{id}/approve`、`POST /jobs/{id}/reject`
