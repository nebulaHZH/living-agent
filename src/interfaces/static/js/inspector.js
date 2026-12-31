/* 右侧检查器：情绪体征、共享便利贴、海马体记忆、沙箱文件树与预览 */

function formatTokens(n) {
  const num = Number(n || 0);
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 1_000) return `${Math.round(num / 1_000)}K`;
  return String(num);
}

async function loadStatus() {
  const data = await api("/status");
  if (data.activity) applyMindActivity(data.activity);
  const e = data.emotion;
  const meta = data.metabolism || {};
  const val = Number(e.valence || 0);
  const aro = Number(e.arousal || 0);
  const eng = Number(meta.energy_ratio ?? e.energy ?? 1.0);
  const engPct = Math.round(Math.max(0, Math.min(1, eng)) * 100);
  const signedVal = `${val >= 0 ? "+" : ""}${val.toFixed(2)}`;

  $("valVal").textContent = signedVal;
  $("aroVal").textContent = aro.toFixed(2);
  $("energyVal").textContent = `${engPct}%`;
  const halfWidth = Math.min(50, Math.abs(val) * 50);
  $("valBar").style.width = `${halfWidth}%`;
  $("valBar").style.marginLeft = val >= 0 ? "50%" : `${50 - halfWidth}%`;
  $("aroBar").style.width = `${Math.round(Math.max(0, Math.min(1, aro)) * 100)}%`;
  const eBar = $("energyBar");
  eBar.style.width = `${engPct}%`;
  eBar.className = "gauge-fill" + (meta.status === "starving" ? " red" : (meta.status === "hungry" ? " amber" : ""));
  const eText = $("energyTokensText");
  if (eText && meta.total_budget) {
    const statusTag = meta.status === "starving" ? " · 饿瘪了" : (meta.status === "hungry" ? " · 有点饿" : "");
    eText.textContent = `今日已用 ${formatTokens(meta.used_tokens)} / ${formatTokens(meta.total_budget)} tokens${statusTag}`;
  }

  $("moodHint").textContent = e.mood_hint || "心情平和自然";
  $("moodReason").textContent = e.last_reason ? `原因：${e.last_reason}` : "暂无近期情绪波动原因";
  $("moodPillText").textContent = `${(e.mood_hint || "平和").split("，")[0]} · 效价 ${signedVal}`;
  $("moodDot").classList.toggle("neg", val < -0.2);

  const mems = data.memories;
  $("memStats").textContent = `${mems.total} 条（残影 ${mems.minimal}）`;

  const stream = data.mind_stream || {};
  $("elapsedHint").textContent = stream.elapsed_hint || "";

  renderNotes(stream.notes || []);

  const curiosities = stream.curiosities || [];
  $("curiosityCount").textContent = `${curiosities.length}/3`;
  const cbox = $("curiosityList");
  cbox.innerHTML = "";
  if (!curiosities.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "暂无惦记的好奇心，聊几句后会长出来";
    cbox.appendChild(empty);
  } else {
    for (const c of curiosities) {
      const row = document.createElement("div");
      row.className = "curiosity-item";
      const txt = document.createElement("span");
      txt.textContent = c;
      const ask = document.createElement("button");
      ask.className = "curiosity-ask";
      ask.type = "button";
      ask.textContent = "聊聊这个";
      ask.onclick = () => {
        $("composerInput").value = `聊聊你惦记的这个：${c}`;
        $("composerInput").focus();
      };
      row.appendChild(txt);
      row.appendChild(ask);
      cbox.appendChild(row);
    }
  }

  const thoughts = stream.thoughts || [];
  const tbox = $("thoughtTimeline");
  tbox.innerHTML = "";
  if (!thoughts.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "尚无内心独白记录";
    tbox.appendChild(empty);
  } else {
    for (const t of [...thoughts].reverse()) {
      const node = document.createElement("div");
      node.className = "thought-node";
      const tm = document.createElement("span");
      tm.className = "thought-time tabular";
      tm.textContent = formatLocalTime(t.at);
      const tx = document.createElement("span");
      tx.textContent = t.text;
      node.appendChild(tm);
      node.appendChild(tx);
      tbox.appendChild(node);
    }
  }
  const mbox = $("memoryList");
  mbox.innerHTML = "";
  if (!mems.items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "海马体暂无记忆";
    mbox.appendChild(empty);
  } else {
    for (const m of mems.items) {
      const card = document.createElement("div");
      card.className = "mem-card" + (m.is_minimal ? " minimal" : "");
      const top = document.createElement("div");
      top.className = "mem-top";
      const topic = document.createElement("span");
      topic.className = "mem-topic";
      topic.textContent = `#${m.id} ${m.topic}`;
      const pill = document.createElement("span");
      pill.className = (m.is_minimal ? "pill-muted" : "pill-sage") + " tabular";
      pill.textContent = `${Math.round(m.retention * 100)}%${m.is_minimal ? " 残影" : ""}`;
      top.appendChild(topic);
      top.appendChild(pill);

      const sum = document.createElement("div");
      sum.className = "mem-summary";
      sum.textContent = m.summary;
      card.appendChild(top);
      card.appendChild(sum);
      if (m.tags && m.tags.length) {
        const foot = document.createElement("div");
        foot.className = "mem-foot";
        foot.textContent = m.tags.map((t) => `#${t}`).join(" ");
        card.appendChild(foot);
      }
      mbox.appendChild(card);
    }
  }
}

function renderNotes(notes) {
  const routines = notes.filter((n) => n.kind === "routine");
  const openTodos = notes.filter((n) => n.kind !== "routine" && !n.done);
  const doneTodos = notes.filter((n) => n.kind !== "routine" && n.done);
  const parts = [];
  if (routines.length) parts.push(`${routines.length} 常驻`);
  if (openTodos.length || !parts.length) parts.push(`${openTodos.length} 待办`);
  $("noteCount").textContent = parts.join(" · ");
  const box = $("noteList");
  box.innerHTML = "";
  if (!notes.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "还没有便利贴，贴几条待办或常驻习惯让氢仔主动推进吧";
    box.appendChild(empty);
    return;
  }
  const ordered = [
    ...routines.reverse(),
    ...openTodos.reverse(),
    ...doneTodos.reverse(),
  ];
  for (const n of ordered) {
    const isRoutine = n.kind === "routine";
    const row = document.createElement("div");
    row.className = "note-item" + (isRoutine ? " routine" : (n.done ? " done" : ""));

    if (isRoutine) {
      const pin = document.createElement("span");
      pin.className = "note-pin";
      pin.textContent = "常驻";
      row.appendChild(pin);
    } else {
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = Boolean(n.done);
      cb.onchange = async () => {
        try {
          await api(`/notes/${encodeURIComponent(n.id)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ done: cb.checked }),
          });
          await loadStatus();
        } catch (err) {
          cb.checked = !cb.checked;
          setToast(`更新便利贴失败：${err.message}`);
        }
      };
      row.appendChild(cb);
    }

    const body = document.createElement("div");
    body.className = "note-body";
    const text = document.createElement("span");
    text.className = "note-text";
    text.textContent = n.text;
    body.appendChild(text);

    const meta = document.createElement("div");
    meta.className = "note-meta";
    const author = document.createElement("span");
    author.className = "note-author" + (n.author === "agent" ? " agent" : "");
    author.textContent = n.author === "agent" ? "氢仔" : "你";
    const del = document.createElement("button");
    del.type = "button";
    del.className = "note-del";
    del.title = "删除";
    del.textContent = "×";
    del.onclick = async () => {
      try {
        await api(`/notes/${encodeURIComponent(n.id)}`, { method: "DELETE" });
        await loadStatus();
      } catch (err) {
        setToast(`删除便利贴失败：${err.message}`);
      }
    };
    meta.append(author, del);
    row.append(body, meta);
    box.appendChild(row);
  }
}

async function addNoteFromInput() {
  const input = $("noteInput");
  const text = input.value.trim();
  if (!text) return;
  const kind = $("noteKindSelect").value || "todo";
  input.value = "";
  try {
    await api("/notes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, kind }),
    });
    await loadStatus();
    setToast(kind === "routine" ? "已贴上常驻提醒" : "已贴上待办便利贴");
  } catch (err) {
    input.value = text;
    setToast(`添加便利贴失败：${err.message}`);
  }
}

const PREVIEWABLE_EXT_RE = /\.(md|markdown|txt|py|js|ts|jsx|tsx|json|ya?ml|toml|ini|cfg|csv|tsv|html?|css|sh|bash|zsh|sql|log|xml|env)$/i;

async function openSandboxPreview(filePath) {
  $("sbPreviewTitle").textContent = filePath;
  $("sbPreviewDownload").href = `/sandbox/download?path=${encodeURIComponent(filePath)}`;
  $("sbPreviewContent").innerHTML = "<div class=\"empty-mini\">正在加载预览...</div>";
  $("sandboxPreviewModal").classList.remove("hidden");
  try {
    const data = await api(`/sandbox/preview?path=${encodeURIComponent(filePath)}`);
    const body = $("sbPreviewContent");
    body.innerHTML = "";
    if (/\.md$|\.markdown$/i.test(filePath)) {
      const md = document.createElement("div");
      md.className = "md-body";
      md.innerHTML = renderMarkdownHTML(data.content || "");
      body.appendChild(md);
    } else {
      const pre = document.createElement("pre");
      pre.className = "sb-preview-pre";
      pre.textContent = data.content || "（空文件）";
      body.appendChild(pre);
    }
    if (data.truncated) {
      const hint = document.createElement("div");
      hint.className = "modal-hint";
      hint.style.marginTop = "10px";
      hint.textContent = "文件内容较长已截断，完整内容请点击右上角下载查看。";
      body.appendChild(hint);
    }
  } catch (err) {
    $("sbPreviewContent").innerHTML = `<div class="empty-mini">无法预览：${err.message}</div>`;
  }
}

async function deleteSandboxFileItem(filePath) {
  if (!window.confirm(`确定删除沙箱文件「${filePath}」吗？`)) return;
  try {
    await api(`/sandbox/file?path=${encodeURIComponent(filePath)}`, { method: "DELETE" });
    await loadSandboxFiles();
    setToast(`已删除 ${filePath}`);
  } catch (err) {
    setToast(`删除失败：${err.message}`);
  }
}

const collapsedSandboxDirs = new Set();
let cachedSandboxFiles = [];

function countTreeFiles(node) {
  let n = node.files.length;
  for (const d of node.dirs) n += countTreeFiles(d);
  return n;
}

function renderSandboxTree(files) {
  const box = $("sandboxFiles");
  box.innerHTML = "";
  if (!files.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "沙箱目录为空";
    box.appendChild(empty);
    return;
  }
  const tree = buildFileTree(files);
  const wrap = document.createElement("div");
  wrap.className = "sb-tree";

  const renderNode = (node, depth) => {
    for (const dir of node.dirs) {
      const isCollapsed = collapsedSandboxDirs.has(dir.fullPath);
      const dirBtn = document.createElement("button");
      dirBtn.type = "button";
      dirBtn.className = "sb-dir-row";
      dirBtn.style.paddingLeft = `${8 + depth * 14}px`;

      const nameEl = document.createElement("span");
      nameEl.className = "sb-name";
      nameEl.title = dir.fullPath;
      nameEl.textContent = `${isCollapsed ? "▸" : "▾"} ${dir.label}/`;

      const cntEl = document.createElement("span");
      cntEl.className = "sb-dir-count tabular";
      cntEl.textContent = String(countTreeFiles(dir));

      dirBtn.append(nameEl, cntEl);
      dirBtn.onclick = () => {
        if (isCollapsed) collapsedSandboxDirs.delete(dir.fullPath);
        else collapsedSandboxDirs.add(dir.fullPath);
        renderSandboxTree(cachedSandboxFiles);
      };
      wrap.appendChild(dirBtn);
      if (!isCollapsed) renderNode(dir, depth + 1);
    }
    for (const f of node.files) {
      const row = document.createElement("div");
      row.className = "sb-file-row";
      row.style.paddingLeft = `${8 + depth * 14}px`;

      const canPreview = PREVIEWABLE_EXT_RE.test(f.basename) || !f.basename.includes(".");
      let nameEl;
      if (canPreview) {
        nameEl = document.createElement("button");
        nameEl.type = "button";
        nameEl.className = "sb-file-name-btn";
        nameEl.title = `点击预览 ${f.path}`;
        nameEl.textContent = f.basename;
        nameEl.onclick = () => openSandboxPreview(f.path);
      } else {
        nameEl = document.createElement("span");
        nameEl.className = "sb-name";
        nameEl.title = f.path;
        nameEl.textContent = f.basename;
      }

      const right = document.createElement("span");
      right.className = "sb-file-right";
      const sizeEl = document.createElement("span");
      sizeEl.className = "sb-file-size tabular";
      sizeEl.textContent = formatBytes(f.size);
      const dl = document.createElement("a");
      dl.className = "dl-link";
      dl.href = `/sandbox/download?path=${encodeURIComponent(f.path)}`;
      dl.textContent = "下载";
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "sb-del-btn";
      delBtn.title = "删除文件";
      delBtn.textContent = "×";
      delBtn.onclick = () => deleteSandboxFileItem(f.path);
      right.append(sizeEl, dl, delBtn);

      row.append(nameEl, right);
      wrap.appendChild(row);
    }
  };
  renderNode(tree, 0);
  box.appendChild(wrap);
}

async function loadSandboxFiles() {
  const files = await api("/sandbox/files");
  cachedSandboxFiles = files;
  $("fileCount").textContent = `${files.length} 个文件`;
  renderSandboxTree(files);
}


function switchTab(tab) {
  $("tabBrainBtn").classList.toggle("active", tab === "brain");
  $("tabMemoryBtn").classList.toggle("active", tab === "memory");
  $("tabSandboxBtn").classList.toggle("active", tab === "sandbox");
  $("tabJobsBtn").classList.toggle("active", tab === "jobs");
  $("tabBrainPanel").classList.toggle("hidden", tab !== "brain");
  $("tabMemoryPanel").classList.toggle("hidden", tab !== "memory");
  $("tabSandboxPanel").classList.toggle("hidden", tab !== "sandbox");
  $("tabJobsPanel").classList.toggle("hidden", tab !== "jobs");
  if (tab !== "jobs") closeSideDiff();
}

async function uploadFiles(fileList) {
  if (!fileList || !fileList.length) return;
  for (const file of fileList) {
    setToast(`正在上传 ${file.name}...`);
    const resp = await fetch(
      `/sandbox/upload?path=${encodeURIComponent(file.name)}&channel=${encodeURIComponent(state.channel)}&session_id=${encodeURIComponent(state.sessionId)}`,
      {
        method: "POST",
        body: file,
      },
    );
    if (!resp.ok) {
      setToast(`上传失败：${file.name}`);
      return;
    }
  }
  setToast("已上传到沙箱 /workspace");
  $("inspector").classList.remove("hidden");
  switchTab("sandbox");
  await loadSandboxFiles();
}


$("tabMemoryBtn").onclick = () => switchTab("memory");
$("tabSandboxBtn").onclick = () => switchTab("sandbox");
$("tabJobsBtn").onclick = () => switchTab("jobs");
$("modeChatBtn").onclick = () => setMode("message");
$("modeEventBtn").onclick = () => setMode("event");
$("btnMoreOpts").onclick = () => $("composerExtra").classList.toggle("hidden");
$("btnAttach").onclick = () => $("filePicker").click();
$("filePicker").onchange = (e) => { uploadFiles(e.target.files); e.target.value = ""; };
$("btnSend").onclick = sendCurrent;

$("btnAddNote").onclick = addNoteFromInput;
$("noteInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing) {
    e.preventDefault();
    addNoteFromInput();
  }
});
$("btnFeedTokens").onclick = async () => {
  try {
    const res = await api("/metabolism/feed", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tokens: 200000 }),
    });
    setToast(`已给氢仔加餐 +200K（当前剩余 ${Math.round((res.energy_ratio || 0) * 100)}%）`);
    await loadStatus();
  } catch (err) { setToast(`投喂失败：${err.message}`); }
};
$("btnThink").onclick = async () => {
  setToast("正在触发内省...");
  try {
    await api("/think", { method: "POST" });
    setToast("内省完成");
    await Promise.all([loadStatus(), loadSandboxFiles()]);
  } catch (err) { setToast(`内省失败：${err.message}`); }
};
$("btnConsolidate").onclick = async () => {
  setToast("正在整理海马体记忆...");
  try {
    const res = await api("/consolidate", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    setToast(`已缩短 ${res.compressed_count} 条记忆`);
    await loadStatus();
  } catch (err) { setToast(`整理失败：${err.message}`); }
};

const dz = $("dropzone");
dz.onclick = () => $("filePicker").click();
dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("over"); };
dz.ondragleave = () => dz.classList.remove("over");
dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove("over"); uploadFiles(e.dataTransfer.files); };

const toggleLiveActivity = () => {
  activityStepsExpanded = !activityStepsExpanded;
  renderLiveActivityPanel();
};
$("btnToggleActivitySteps").onclick = toggleLiveActivity;
$("liveActivitySummary").onclick = toggleLiveActivity;
$("btnExpandActivityModal").onclick = () => {
  $("activityDetailModal").classList.remove("hidden");
  renderLiveActivityPanel();
};
$("btnCloseActivityModal").onclick = () => $("activityDetailModal").classList.add("hidden");
$("activityDetailModal").addEventListener("click", (ev) => {
  if (ev.target === $("activityDetailModal")) $("activityDetailModal").classList.add("hidden");
});

