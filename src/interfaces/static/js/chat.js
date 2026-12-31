/* 会话管理、消息流渲染、输入框与 WebSocket 实时推送 */

let activityStepsExpanded = false;

function buildStepListNodes(container, steps) {
  container.innerHTML = "";
  if (!steps.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "尚无详细思考步骤";
    container.appendChild(empty);
    return;
  }
  for (const s of steps) {
    const row = document.createElement("div");
    row.className = `thinking-step ${s.kind || "thought"}`;
    const tag = document.createElement("span");
    tag.className = "thinking-step-tag";
    tag.textContent = s.kind === "tool" ? "行动" : (s.kind === "speaking" ? "回复" : "思考");
    const txt = document.createElement("span");
    txt.textContent = s.text || "";
    row.append(tag, txt);
    container.appendChild(row);
  }
  container.scrollTop = container.scrollHeight;
}

function renderLiveActivityPanel() {
  const isThinking = mindActivity.state === "thinking";
  const steps = Array.isArray(mindActivity.steps) ? mindActivity.steps : [];
  const taskText = mindActivity.task || (isThinking ? "正在处理当前事件…" : "暂无近期活动");
  const detailText = isThinking
    ? (mindActivity.detail || "正在思考…")
    : (steps.length ? `最近一次共 ${steps.length} 步（点击展开回看）` : "空闲待命中");

  const dot = $("liveActivityDot");
  if (dot) dot.className = "status-dot" + (isThinking ? " on" : "");
  const badge = $("liveActivityBadge");
  if (badge) {
    badge.className = isThinking ? "pill-amber" : "pill-sage";
    badge.textContent = isThinking ? "思考中" : "空闲";
  }
  const taskEl = $("liveActivityTask");
  if (taskEl) taskEl.textContent = taskText;
  const detailEl = $("liveActivityDetail");
  if (detailEl) detailEl.textContent = detailText;

  const toggleBtn = $("btnToggleActivitySteps");
  if (toggleBtn) toggleBtn.textContent = activityStepsExpanded ? "收起" : `展开${steps.length ? `(${steps.length})` : ""}`;

  const stepsBox = $("liveActivitySteps");
  if (stepsBox) {
    stepsBox.classList.toggle("hidden", !activityStepsExpanded);
    if (activityStepsExpanded) buildStepListNodes(stepsBox, steps);
  }

  const modal = $("activityDetailModal");
  if (modal && !modal.classList.contains("hidden")) {
    $("activityModalBadge").className = isThinking ? "pill-amber" : "pill-sage";
    $("activityModalBadge").textContent = isThinking ? "思考中" : "已完成";
    $("activityModalTask").textContent = taskText;
    buildStepListNodes($("activityModalSteps"), steps);
  }
}

function focusLiveActivityInMindStream() {
  $("inspector").classList.remove("hidden");
  switchTab("brain");
  activityStepsExpanded = true;
  renderLiveActivityPanel();
}

function renderThinkingIndicator() {
  const existing = $("thinkingBubble");
  if (existing) existing.remove();
  if (mindActivity.state !== "thinking") return;
  const cur = scopedKey(state.channel, state.sessionId);
  const target = mindActivity.channel && mindActivity.session_id
    ? scopedKey(mindActivity.channel, mindActivity.session_id)
    : "";
  if (target && target !== cur) return;
  const empty = $("emptyState");
  if (empty) empty.remove();
  const list = $("messageList");
  const wrap = document.createElement("div");
  wrap.className = "thinking-bubble";
  wrap.id = "thinkingBubble";
  wrap.title = "点击在右侧「意识流」查看详细思考过程";
  wrap.onclick = focusLiveActivityInMindStream;
  wrap.innerHTML = "<div class=\"agent-avatar\"><span class=\"agent-avatar-dot\"></span></div><span>正在思考…（点击查看意识流）</span><span class=\"thinking-dots\"><span></span><span></span><span></span></span>";
  list.appendChild(wrap);
  const stream = $("stream");
  stream.scrollTop = stream.scrollHeight;
}

function applyMindActivity(act) {
  mindActivity = act || { state: "idle", task: "", detail: "", channel: "", session_id: "", steps: [] };
  const pill = $("mindStatePill");
  if (pill) {
    if (mindActivity.state === "thinking") {
      pill.className = "pill-amber";
      pill.textContent = "思考中";
    } else {
      pill.className = "pill-sage";
      pill.textContent = "空闲";
    }
  }
  if (mindActivity.state === "thinking") {
    setToast(mindActivity.task ? `氢仔：${mindActivity.task}` : "氢仔正在思考…");
  } else {
    setToast("Enter 发送 · Shift+Enter 换行");
  }
  renderLiveActivityPanel();
  renderThinkingIndicator();
}

// 抽出历史里整行的 `[图片: 文件名]` 占位，返回剩余文字与文件名列表
const IMAGE_LINE_RE = /^\[图片: ([^\]\r\n]+)\]$/;
function splitImageLines(content) {
  const names = [];
  const rest = [];
  for (const line of String(content).split("\n")) {
    const m = IMAGE_LINE_RE.exec(line.trim());
    if (m) names.push(m[1]);
    else rest.push(line);
  }
  return { text: rest.join("\n").trim(), names };
}

// 图片放大遮罩：懒创建一次后复用；点遮罩（含图本身）或按 Esc 关闭
let lightboxEl = null;
let lightboxImg = null;

function onLightboxKey(e) {
  if (e.key === "Escape") closeLightbox();
}

function closeLightbox() {
  if (!lightboxEl) return;
  lightboxEl.hidden = true;
  lightboxImg.removeAttribute("src");
  document.body.classList.remove("lightbox-open");
  document.removeEventListener("keydown", onLightboxKey);
}

function openLightbox(src, alt) {
  if (!lightboxEl) {
    lightboxEl = document.createElement("div");
    lightboxEl.className = "lightbox";
    lightboxEl.hidden = true; // 创建即隐藏，避免 appendChild 瞬间闪出黑底
    lightboxEl.setAttribute("role", "dialog");
    lightboxEl.setAttribute("aria-modal", "true");
    lightboxEl.setAttribute("aria-label", "图片预览");
    lightboxImg = document.createElement("img");
    lightboxImg.className = "lightbox-img";
    lightboxEl.appendChild(lightboxImg);
    lightboxEl.addEventListener("click", closeLightbox);
    document.body.appendChild(lightboxEl);
  }
  lightboxImg.src = src;
  lightboxImg.alt = alt;
  lightboxEl.hidden = false;
  document.body.classList.add("lightbox-open");
  document.addEventListener("keydown", onLightboxKey);
}

function buildImage(name) {
  const img = document.createElement("img");
  img.className = "msg-image";
  img.src = "/attachments/" + encodeURIComponent(name);
  img.alt = name;
  img.loading = "lazy";
  img.addEventListener("click", () => openLightbox(img.src, name));
  return img;
}

function appendMessage(role, content, meta = "", isProactive = false) {
  const thinkingEl = $("thinkingBubble");
  if (thinkingEl) thinkingEl.remove();
  const empty = $("emptyState");
  if (empty) empty.remove();
  const list = $("messageList");

  if (role === "user") {
    const wrap = document.createElement("div");
    wrap.className = "msg-user-wrap";
    const { text, names } = splitImageLines(content);
    const bubble = document.createElement("div");
    bubble.className = "msg-user";
    bubble.textContent = text;
    // 只有图没有文字时不留空气泡；有文字时图片放进气泡内
    if (text || !names.length) wrap.appendChild(bubble);
    if (names.length) {
      const box = text ? bubble : document.createElement("div");
      names.forEach((n) => box.appendChild(buildImage(n)));
      if (!text) wrap.appendChild(box);
    }
    list.appendChild(wrap);
  } else if (role === "event") {
    const wrap = document.createElement("div");
    wrap.className = "msg-event-wrap";
    const pill = document.createElement("div");
    pill.className = "msg-event";
    const dot = document.createElement("span");
    dot.className = "event-dot";
    const txt = document.createElement("span");
    txt.textContent = content;
    pill.appendChild(dot);
    pill.appendChild(txt);
    wrap.appendChild(pill);
    list.appendChild(wrap);
  } else {
    const wrap = document.createElement("div");
    wrap.className = "msg-agent";
    const avatar = document.createElement("div");
    avatar.className = "agent-avatar";
    const adot = document.createElement("span");
    adot.className = "agent-avatar-dot";
    avatar.appendChild(adot);

    const body = document.createElement("div");
    body.className = "agent-body";
    const head = document.createElement("div");
    head.className = "agent-meta";
    const name = document.createElement("span");
    name.className = "agent-name";
    name.textContent = "living-agent";
    head.appendChild(name);
    if (isProactive) {
      const badge = document.createElement("span");
      badge.className = "proactive-pill";
      badge.textContent = "主动消息";
      head.appendChild(badge);
    }
    if (meta) {
      const time = document.createElement("span");
      time.className = "agent-time tabular";
      time.textContent = meta;
      head.appendChild(time);
    }
    const text = document.createElement("div");
    text.className = "agent-text md-body";
    text.innerHTML = renderMarkdownHTML(content);
    const actions = document.createElement("div");
    actions.className = "msg-actions";
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "copy-md-btn";
    copyBtn.textContent = "复制 Markdown";
    copyBtn.onclick = async () => {
      await copyTextToClipboard(content);
      copyBtn.textContent = "已复制 ✓";
      setTimeout(() => { copyBtn.textContent = "复制 Markdown"; }, 1400);
    };
    actions.appendChild(copyBtn);
    body.appendChild(head);
    body.appendChild(text);
    body.appendChild(actions);
    wrap.appendChild(avatar);
    wrap.appendChild(body);
    list.appendChild(wrap);
  }

  const stream = $("stream");
  stream.scrollTop = stream.scrollHeight;
  if (mindActivity.state === "thinking") renderThinkingIndicator();
}

function sessionTitle(s) {
  if (s && s.title) return s.title;
  if (s && s.channel === "agent" && s.session_id && s.session_id.includes(":")) {
    const [ag, jid] = s.session_id.split(":", 2);
    return `任务 #${jid} · ${ag}`;
  }
  return "新对话";
}

function updateActiveHeaderTitle() {
  const cur = scopedKey(state.channel, state.sessionId);
  const hit = state.sessions.find((x) => x.scoped_session_id === cur);
  $("activeTitle").textContent = sessionTitle(hit || { channel: state.channel, session_id: state.sessionId, title: "新对话" });
}

async function deleteSessionItem(s, ev) {
  ev.stopPropagation();
  const title = sessionTitle(s);
  if (!window.confirm(`确定删除会话「${title}」吗？（只删短期记录，不影响海马体长期记忆）`)) return;
  try {
    await api(`/sessions?channel=${encodeURIComponent(s.channel)}&session_id=${encodeURIComponent(s.session_id)}`, {
      method: "DELETE",
    });
    const key = s.scoped_session_id;
    delete state.unread[key];
    delete pendingUserMsgs[key];
    state.sessions = state.sessions.filter((x) => x.scoped_session_id !== key);
    if (scopedKey(state.channel, state.sessionId) === key) {
      if (state.sessions.length) {
        await switchSession(state.sessions[0].channel, state.sessions[0].session_id);
      } else {
        await createNewSession();
      }
    } else {
      renderSessions();
    }
    setToast(`已删除会话「${title}」`);
  } catch (err) {
    setToast(`删除失败：${err.message}`);
  }
}

async function createNewSession() {
  const curKey = scopedKey(state.channel, state.sessionId);
  const curObj = state.sessions.find((x) => x.scoped_session_id === curKey);
  const hasMessages = $("messageList").querySelector(".msg-user, .msg-agent") !== null;
  if (state.channel === "web" && !hasMessages && curObj && !curObj.last_content) {
    $("composerInput").focus();
    setToast("已在新的空白对话中");
    return;
  }
  const newSid = `s_${Date.now().toString(36)}`;
  await switchSession("web", newSid);
  $("composerInput").focus();
}

function renderSessions() {
  const cur = scopedKey(state.channel, state.sessionId);
  const box = $("sessionList");
  box.innerHTML = "";
  for (const s of state.sessions) {
    const key = s.scoped_session_id;
    const btn = document.createElement("button");
    btn.className = "session-item" + (key === cur ? " active" : "");
    btn.onclick = () => switchSession(s.channel, s.session_id);

    const top = document.createElement("div");
    top.className = "session-top";
    const nameWrap = document.createElement("div");
    nameWrap.className = "session-name-wrap";
    const name = document.createElement("span");
    name.className = "session-name";
    name.textContent = sessionTitle(s);
    const pill = document.createElement("span");
    pill.className = "chan-pill";
    pill.textContent = channelLabel(s.channel);
    nameWrap.appendChild(name);
    nameWrap.appendChild(pill);
    top.appendChild(nameWrap);

    const right = document.createElement("div");
    right.className = "session-top-right";
    if (state.unread[key]) {
      const badge = document.createElement("span");
      badge.className = "unread-badge tabular";
      badge.textContent = String(state.unread[key]);
      right.appendChild(badge);
    } else if (s.last_at) {
      const t = document.createElement("span");
      t.className = "session-time tabular";
      t.textContent = formatLocalTime(s.last_at);
      right.appendChild(t);
    }
    const delBtn = document.createElement("span");
    delBtn.className = "session-del-btn";
    delBtn.title = "删除该会话";
    delBtn.textContent = "×";
    delBtn.onclick = (ev) => deleteSessionItem(s, ev);
    right.appendChild(delBtn);
    top.appendChild(right);

    const preview = document.createElement("div");
    preview.className = "session-preview";
    preview.textContent = s.last_content || "暂无消息";
    btn.appendChild(top);
    btn.appendChild(preview);
    box.appendChild(btn);
  }
  updateActiveHeaderTitle();
}

async function loadSessions() {
  const list = await api("/sessions");
  const cur = scopedKey(state.channel, state.sessionId);
  if (!list.some((x) => x.scoped_session_id === cur)) {
    list.unshift({
      scoped_session_id: cur,
      channel: state.channel,
      session_id: state.sessionId,
      title: "新对话",
      last_content: "",
      last_at: "",
    });
  }
  state.sessions = list;
  renderSessions();
}

const pendingUserMsgs = {}; // scopedKey -> [{ id, role, content }]
let nextPendingMsgId = 1;

async function loadMessages() {
  const reqChannel = state.channel;
  const reqSession = state.sessionId;
  const key = scopedKey(reqChannel, reqSession);
  const url = `/messages?channel=${encodeURIComponent(reqChannel)}&session_id=${encodeURIComponent(reqSession)}&limit=80`;
  const rows = await api(url);
  // 防止快速切换会话时旧请求覆盖新会话画面
  if (state.channel !== reqChannel || state.sessionId !== reqSession) return;
  $("messageList").innerHTML = "";
  for (const r of rows) {
    const ts = formatLocalTime(r.created_at);
    appendMessage(r.role === "assistant" ? "assistant" : "user", r.content, ts);
  }
  const pendings = pendingUserMsgs[key] || [];
  const confirmed = new Set(rows.filter((r) => r.role === "user").slice(-5).map((r) => r.content));
  const remaining = [];
  for (const p of pendings) {
    if (confirmed.has(p.content)) continue;
    remaining.push(p);
    appendMessage(p.role, p.content);
  }
  pendingUserMsgs[key] = remaining;
  renderEmptyIfNeeded();
  renderThinkingIndicator();
}

async function switchSession(channel, sessionId) {
  state.channel = channel;
  state.sessionId = sessionId;
  delete state.unread[scopedKey(channel, sessionId)];
  updateActiveHeaderTitle();
  $("activeChannel").textContent = channelLabel(channel);
  renderSessions();
  await loadMessages();
}


function setMode(mode) {
  state.mode = mode;
  const isChat = mode === "message";
  $("modeChatBtn").classList.toggle("active", isChat);
  $("modeEventBtn").classList.toggle("active", !isChat);
  $("composerInput").placeholder = isChat
    ? "输入消息，或切换「事件」模拟外部感知..."
    : "输入模拟外部事件（例如：收到重要合同邮件...）";
}

// ── 图片附件：选择 / 粘贴 / 拖拽 → POST /attachments → 发送时随 /inbox 的 attachments 字段带出 ──
// 发送通道选 /inbox（HTTP）而不是 /ws：/ws 在本项目里只做服务端推送，客户端消息一直走 /inbox，
// 而 InboxRequest 已有 attachments 字段，沿用它改动最小也最稳。
let pendingImages = []; // { id, name, previewUrl, status: "uploading" | "ready" | "error", path, error }
let nextImageId = 1;

function renderImagePreviews() {
  const box = $("imagePreviews");
  box.innerHTML = "";
  box.classList.toggle("hidden", pendingImages.length === 0);
  for (const img of pendingImages) {
    const thumb = document.createElement("div");
    thumb.className = `img-thumb ${img.status}`;
    thumb.title = img.status === "error" ? img.error : img.name;
    const pic = document.createElement("img");
    pic.src = img.previewUrl;
    pic.alt = img.name;
    const x = document.createElement("button");
    x.type = "button";
    x.className = "img-thumb-x";
    x.title = "移除";
    x.textContent = "×";
    x.onclick = () => removePendingImage(img.id);
    thumb.append(pic, x);
    if (img.status === "error") {
      const err = document.createElement("div");
      err.className = "img-thumb-err";
      err.textContent = "失败";
      thumb.appendChild(err);
    }
    box.appendChild(thumb);
  }
}

function removePendingImage(id) {
  const hit = pendingImages.find((x) => x.id === id);
  if (hit) URL.revokeObjectURL(hit.previewUrl);
  pendingImages = pendingImages.filter((x) => x.id !== id);
  renderImagePreviews();
}

async function uploadOneImage(file) {
  const item = { id: nextImageId++, name: file.name || "image", previewUrl: URL.createObjectURL(file), status: "uploading", path: "", error: "" };
  pendingImages.push(item);
  renderImagePreviews();
  try {
    const form = new FormData();
    form.append("file", file, item.name);
    const resp = await fetch("/attachments", { method: "POST", body: form });
    if (!resp.ok) {
      let detail = `上传失败（${resp.status}）`;
      try { detail = (await resp.json()).detail || detail; } catch { /* 非 JSON 响应沿用默认文案 */ }
      throw new Error(detail);
    }
    item.path = (await resp.json()).path;
    item.status = "ready";
  } catch (err) {
    item.status = "error";
    item.error = err.message;
    setToast(`图片上传失败：${err.message}`);
  }
  renderImagePreviews();
}

function addImageFiles(files) {
  const images = Array.from(files || []).filter((f) => !f.type || f.type.startsWith("image/"));
  if (!images.length) return false;
  images.forEach(uploadOneImage);
  return true;
}

function hasFiles(e) {
  return Array.from(e.dataTransfer ? e.dataTransfer.types : []).includes("Files");
}

async function sendCurrent() {
  const typed = $("composerInput").value.trim();
  if (pendingImages.some((x) => x.status === "uploading")) {
    setToast("图片还在上传，请稍候再发送");
    return;
  }
  const images = pendingImages.filter((x) => x.status === "ready");
  if (!typed && !images.length) return;
  const content = typed || "[图片]"; // /inbox 要求 content 非空，纯图片消息给个占位正文
  const attachments = images.map((x) => x.path);
  // 与后端 stored_content() 的入库格式一致，loadMessages 才能把乐观显示的消息与历史记录对上
  const shown = attachments.length ? `${content}\n${attachments.map((p) => `[图片: ${p.split(/[\\/]/).pop()}]`).join("\n")}` : content;
  const reqChannel = state.channel;
  const reqSession = state.sessionId;
  const key = scopedKey(reqChannel, reqSession);
  const kind = state.mode;
  const wait = $("waitToggle").checked;
  const sender = $("senderInput").value.trim();
  const tags = $("tagsInput").value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
  const role = kind === "event" ? "event" : "user";
  const pendingItem = { id: nextPendingMsgId++, role, content: shown };
  if (!pendingUserMsgs[key]) pendingUserMsgs[key] = [];
  pendingUserMsgs[key].push(pendingItem);

  $("composerInput").value = "";
  // 发出即清空预览（防止重复发送）；请求失败时在 catch 里放回，不丢用户已选的图
  const sentImages = pendingImages;
  pendingImages = [];
  renderImagePreviews();
  appendMessage(role, shown);
  setToast(wait ? "正在思考..." : "已进入意识流队列");

  const metadata = {};
  if (reviewContext) metadata.review_context = { ...reviewContext };

  try {
    const res = await api("/inbox", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        channel: reqChannel,
        session_id: reqSession,
        content,
        sender,
        kind,
        tags,
        metadata,
        attachments,
        wait,
      }),
    });
    const stillHere = state.channel === reqChannel && state.sessionId === reqSession;
    if (res.accepted === false) {
      setToast(`未唤醒：${res.reason}`);
    } else if (wait && res.result) {
      setToast(res.result.blocked_reason ? `主动发声被拦截：${res.result.blocked_reason}` : "Enter 发送 · Shift+Enter 换行");
      if (stillHere && !res.result.sent_outbox && res.result.thought) {
        appendMessage("event", `（内部思考·未发声）${res.result.thought}`);
      }
    } else {
      setToast("已排队，等待回复推送");
    }
    if (wait) {
      pendingUserMsgs[key] = (pendingUserMsgs[key] || []).filter((x) => x.id !== pendingItem.id);
    }
    sentImages.forEach((x) => URL.revokeObjectURL(x.previewUrl));
    await Promise.all([loadStatus(), loadSessions(), loadSandboxFiles(), loadJobs()]);
  } catch (err) {
    pendingImages = [...sentImages, ...pendingImages];
    renderImagePreviews();
    pendingUserMsgs[key] = (pendingUserMsgs[key] || []).filter((x) => x.id !== pendingItem.id);
    setToast(`出错：${err.message}`);
    if (state.channel === reqChannel && state.sessionId === reqSession) {
      appendMessage("event", `发送失败：${err.message}`);
    }
    if (err.status === 503) openSettings();
  }
}

function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?include_status=1`);
  ws.onopen = () => {
    $("brandDot").classList.add("on");
    $("footerDot").classList.add("on");
    $("connText").textContent = "已连接 · 实时推送";
  };
  ws.onclose = () => {
    $("brandDot").classList.remove("on");
    $("footerDot").classList.remove("on");
    $("connText").textContent = "连接断开，重连中...";
    setTimeout(connectWS, 2000);
  };
  ws.onmessage = async (ev) => {
    let item;
    try { item = JSON.parse(ev.data); } catch { return; }
    if (item.type === "mind_status") {
      applyMindActivity(item);
      if (item.state === "idle") {
        await Promise.all([loadStatus(), loadSessions()]);
      }
      return;
    }
    if (item.type === "mind_error") {
      const errKey = scopedKey(item.channel, item.session_id);
      const curKey = scopedKey(state.channel, state.sessionId);
      setToast(`思考出错：${item.error || "未知异常"}`);
      if (errKey === curKey) {
        appendMessage("event", `思考出错（已保留你的消息，可重试）：${item.error || "未知异常"}`);
      }
      await Promise.all([loadStatus(), loadSessions()]);
      return;
    }
    if (item.type === "worker_trace") {
      handleWorkerTraceEvent(item);
      if (item.event === "round_end") {
        await loadJobs();
      }
      return;
    }
    const key = scopedKey(item.channel, item.session_id);
    const cur = scopedKey(state.channel, state.sessionId);
    if (key === cur) {
      const ts = formatLocalTime(item.created_at);
      appendMessage("assistant", item.content, ts, Boolean(item.is_proactive));
    } else {
      state.unread[key] = (state.unread[key] || 0) + 1;
      setToast(`收到 ${key} 新消息`);
    }
    if (item.id) {
      fetch(`/outbox/${item.id}/ack`, { method: "POST" }).catch(() => {});
    }
    await Promise.all([loadSessions(), loadStatus(), loadSandboxFiles(), loadJobs()]);
  };
}

$("btnToggleNew").onclick = createNewSession;
$("btnRefreshSessions").onclick = loadSessions;
$("btnToggleInspector").onclick = () => $("inspector").classList.toggle("hidden");
$("moodPillBtn").onclick = () => {
  $("inspector").classList.remove("hidden");

};
$("tabBrainBtn").onclick = () => switchTab("brain");

let imeComposing = false;
let lastCompositionEnd = 0;
$("composerInput").addEventListener("compositionstart", () => { imeComposing = true; });
$("composerInput").addEventListener("compositionend", () => {
  imeComposing = false;
  lastCompositionEnd = Date.now();
});
$("composerInput").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229 || imeComposing || Date.now() - lastCompositionEnd < 200) return;
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendCurrent();
  }
});
$("btnImage").onclick = () => $("imagePicker").click();
$("imagePicker").onchange = (e) => { addImageFiles(e.target.files); e.target.value = ""; };
// 粘贴：整个对话区（含输入框）；剪贴板里没有图片时不拦截，文字照常粘贴
document.querySelector("main.main").addEventListener("paste", (e) => {
  const cd = e.clipboardData;
  if (!cd) return;
  let files = Array.from(cd.files);
  if (!files.length) { // Firefox 粘贴截图时 files 常为空，图在 items 里
    files = Array.from(cd.items)
      .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
      .map((it) => it.getAsFile())
      .filter((f) => f !== null);
  }
  if (addImageFiles(files)) e.preventDefault();
});
// 拖拽：用计数器避免 dragenter/dragleave 在子元素间切换时遮罩闪烁；右侧沙箱面板在 main 之外，不受影响
let dragDepth = 0;
const dropZone = document.querySelector("main.main");
dropZone.addEventListener("dragenter", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  $("dropOverlay").classList.remove("hidden");
});
dropZone.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
dropZone.addEventListener("dragleave", () => { // 部分浏览器此时 types 已为空，不能再用 hasFiles 判断
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) $("dropOverlay").classList.add("hidden");
});
dropZone.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $("dropOverlay").classList.add("hidden");
  if (!addImageFiles(e.dataTransfer.files)) setToast("只支持拖入图片文件");
});
$("btnCloseSbPreview").onclick = () => $("sandboxPreviewModal").classList.add("hidden");
$("sandboxPreviewModal").addEventListener("click", (ev) => {
  if (ev.target === $("sandboxPreviewModal")) $("sandboxPreviewModal").classList.add("hidden");
});
