# 跨平台低 Token 桌面感知与控制方案（备忘）

> 状态：**待讨论**（仅记录思路与验收标准，尚未进入编码阶段）

## 1. 背景与核心原则

让氢仔获得“看到桌面”乃至“操作桌面”的外部感知与行动能力，但**不走「持续截屏 + 多模态大模型」路线**（token 消耗过高、延迟大、小字易错）。

核心设计原则：
1. **纯文本优先，零云端视觉 token**：优先读取系统原生无障碍 UI 树（文字 100% 准确），仅在自绘界面/画布/图片场景降级到系统自带免费离线 OCR。
2. **macOS + Windows 跨平台统一**：上层工具与业务只面对一套统一抽象接口，底层按 `sys.platform` 分发（沿用 `src/interfaces/autostart.py` 的跨平台模式）。
3. **先只读感知，后受控操作**：第一阶段只做只读“看桌面”，稳定后再叠加带审批护栏的桌面操作。
4. **隐私与安全默认保守**：界面提供总开关（默认关闭）、应用黑名单、严格跳过密码输入框。

---

## 2. 跨平台统一抽象与底层实现

### 2.1 统一工具接口（规划）

- `get_desktop_context()`（~30 tokens）
  - 返回当前前台 App、窗口标题、浏览器当前标签页 URL（如适用）、主要打开应用列表。
- `read_active_window(max_chars=4000)`（~200–800 tokens）
  - 读取当前前台窗口的精简 UI 树文本；UI 树稀疏/为空时自动降级到本地离线 OCR。
  - 返回结构附带质量元信息：`source`、`confidence`、`truncated`、`permission_ok`、`warning`。
- （后续阶段）受控操作：`find_element(query)`、`click_element(id)`、`type_text(...)`、`open_app(...)`，按 UI 树元素和差分（diff）驱动，避免盲猜坐标。

### 2.2 macOS 与 Windows 1:1 底层对照

| 能力 | macOS (`darwin`) | Windows (`win32`) | Token / 依赖成本 |
| --- | --- | --- | --- |
| **前台 App + 窗口标题** | `osascript`（系统自带） | 标准库 `ctypes` 调 Win32 API（`GetForegroundWindow` 等） | ~30 tokens，零第三方依赖 |
| **读窗口文字 / 按钮（UI 树）** | `AXUIElement`（辅助功能 API） | **UI Automation (UIA)**（Win10/11 原生） | ~200–600 tokens，精确纯文本 |
| **本地离线 OCR 兜底** | 原生 `Vision.framework`（`VNRecognizeTextRequest`） | 原生 `Windows.Media.Ocr`（Win10/11 内置中英文 OCR） | 免费离线，零视觉 token |
| **后续桌面控制（可选）** | `AX` Action + `osascript` / `CGEvent` | UIA `Invoke` / `Value` Pattern + Win32 `SendInput` | 按元素操作 + 变更 Diff |

**双端权限差异**：
- **macOS**：首次读 UI 树 / OCR 需在「系统设置 → 隐私与安全性」授予「辅助功能」与「屏幕录制」权限。
- **Windows**：默认可读取前台窗口与 UIA 树，无需额外手工授权弹窗。

---

## 3. 准确度判断与验收标准

### 3.1 两类误差模型
- **UI 树（AX / UIA）**：文字来自系统内存控件，**字本身 100% 准确**，主要风险是**漏读 / 读空**（Canvas、图片、游戏、未暴露无障碍节点的 Electron 界面、未授权）。
- **本地 OCR**：覆盖所有画面，主要风险是**小字/代码符号认错**（`1/l/I`、`0/O`）与**多栏排版顺序错乱**。

### 3.2 运行时自动质量判定
1. **稀疏度检查（触发 OCR 降级）**：窗口尺寸正常但 UI 树提取的正文有效字符 `< 阈值`（如 `< 20` 字）时，自动切到本地离线 OCR 兜底。
2. **OCR 置信度评估**：macOS `Vision` 直接统计每行 `confidence`（均值/最低分）；低置信度（如 `< 0.75`）显式标记 `low_confidence: true`。
3. **透明透传给 Agent**：返回明确标注 `source`（`ax_tree` / `uia` / `vision_ocr` / `win_ocr`）、`confidence`、`truncated`、`permission_ok`，让氢仔在信息不全或置信度低时主动确认，而非编造结论。

### 3.3 离线与端到端验收清单

| 测试场景 | 测试重点 | 合格标准 |
| --- | --- | --- |
| **原生应用**（终端、访达/资源管理器、微信/企微） | UI 树直出文本完整度 | 关键信息召回 ≥ 95%，延迟 `< 500ms` |
| **浏览器**（文档页、GitHub、控制台报错） | URL + 核心正文提取，过滤导航噪声 | URL 准确，单次输出 `≤ 800 tokens` |
| **IDE / Electron**（Cursor / VS Code） | 编辑器内容 + 报错面板 | 至少能读出当前文件名与报错信息 |
| **纯画面 / 画布**（图片预览、PDF 扫描件） | UI 树判空后自动切 OCR | 自动降级成功，关键行可读 |
| **安全与异常边界**（密码框、锁屏、未授权） | 隐私保护与优雅报错 | 绝不读取密码框（`AXSecureTextField` / `IsPassword`），未授权返回明确指引 |

**端到端盲测**：打开真实报错或聊天窗口但不粘贴内容，直接问氢仔“屏幕上现在报什么错 / 刚才聊到哪了”，统计 10 轮中的准确回答率。

---

## 4. 分阶段落地路线

1. **Phase 1：跨平台只读按需看桌面**
   - 实现 `src/agent/desktop_tools.py`（统一抽象 + `darwin` / `win32` 实现）。
   - 页面增加「允许感知桌面」总开关（默认关闭）与隐私黑名单。
   - 补齐单测（含平台 mock）并在 macOS / Windows 跑通 5 类场景验收。
2. **Phase 2：轻量环境感知（类似 Screenpipe 极简版）**
   - 可选按窗口切换事件记录极简上下文，低成本接入 `MindLoop` 外部感知流（不常驻调 LLM）。
3. **Phase 3：受控桌面操作（按需）**
   - 基于同一套 UI 树加 `find_element` / `click_element` / `type_text`，配套动作级审批与急停开关。

---

## 5. 待后续讨论拍板的问题

- 第一阶段是否只做「按需调用工具看桌面」，还是同步接进 `MindLoop` 做事件感知？
- 默认隐私黑名单应包含哪些应用（如密码管理器、银行/支付、个人聊天软件等）？
- 是否需要为极少数纯视觉场景保留一个手动触发的“发送局部截图”逃生口？
- Windows 端是否接受引入轻量 `comtypes` / `uiautomation`，还是优先零依赖 PowerShell / `ctypes`？
