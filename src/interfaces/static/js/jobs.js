/* 委派任务列表、实时工作流追踪、代码 Diff 审阅与行内评论 */

const JOB_STATUS_META = {
  pending_approval: { label: "待审批", cls: "pill-amber" },
  running: { label: "执行中", cls: "pill-amber" },
  succeeded: { label: "已完成", cls: "pill-sage" },
  merged: { label: "已合并", cls: "pill-sage" },
  discarded: { label: "已丢弃", cls: "pill-muted" },
  failed: { label: "失败", cls: "pill-red" },
  rejected: { label: "已拒绝", cls: "pill-muted" },
};

async function loadJobs() {
  const jobs = await api("/jobs?limit=30");
  const pendingCount = jobs.filter(
    (j) => j.status === "pending_approval" || (j.status === "succeeded" && j.branch_name)
  ).length;
  $("jobStats").textContent = `${jobs.length} 个`;
  const badge = $("pendingJobBadge");
  badge.textContent = String(pendingCount);
  badge.classList.toggle("hidden", pendingCount === 0);

  const box = $("jobList");
  box.innerHTML = "";
  if (!jobs.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "暂无委派任务";
    box.appendChild(empty);
    return;
  }
  for (const j of jobs) {
    const waitingMerge = j.status === "succeeded" && Boolean(j.branch_name);
    const meta = waitingMerge
      ? { label: "待合并", cls: "pill-amber" }
      : (JOB_STATUS_META[j.status] || { label: j.status, cls: "pill-muted" });
    const card = document.createElement("div");
    card.className = "job-card" + (j.status === "pending_approval" || waitingMerge ? " pending" : "");

    const top = document.createElement("div");
    top.className = "card-head";
    const title = document.createElement("span");
    title.style.fontSize = "12.5px";
    title.style.fontWeight = "600";
    const roundSuffix = j.rounds && j.rounds > 1 ? ` · 第 ${j.rounds} 轮` : "";
    title.textContent = `${j.title || `${j.agent} 任务`}${roundSuffix}`;
    const pill = document.createElement("span");
    pill.className = meta.cls;
    pill.textContent = meta.label;
    top.appendChild(title);
    top.appendChild(pill);

    const cwdEl = document.createElement("div");
    cwdEl.className = "job-meta";
    cwdEl.textContent = j.branch_name ? `目录：${j.cwd} · 分支：${j.branch_name}` : `目录：${j.cwd}`;

    const promptEl = document.createElement("div");
    promptEl.className = "job-prompt";
    promptEl.textContent = j.prompt;

    card.appendChild(top);
    card.appendChild(cwdEl);
    card.appendChild(promptEl);

    if (j.diff_summary) {
      const diffEl = document.createElement("div");
      diffEl.className = "job-output";
      diffEl.textContent = `改动摘要：\n${j.diff_summary}`;
      card.appendChild(diffEl);
    }

    if (j.output_summary || j.error) {
      const out = document.createElement("div");
      out.className = "job-output";
      out.textContent = j.output_summary || j.error;
      card.appendChild(out);
    }

    if (waitingMerge) {
      const inspectRow = document.createElement("div");
      inspectRow.className = "btn-grid";
      const traceBtn = document.createElement("button");
      traceBtn.className = "sec-btn";
      traceBtn.textContent = "查看交互过程";
      traceBtn.onclick = () => openJobDetail(j, "trace");
      const diffBtn = document.createElement("button");
      diffBtn.className = "sec-btn";
      diffBtn.textContent = "查看代码 Diff";
      diffBtn.onclick = () => openJobDetail(j, "diff");
      inspectRow.appendChild(traceBtn);
      inspectRow.appendChild(diffBtn);
      card.appendChild(inspectRow);

      const actions = document.createElement("div");
      actions.className = "btn-grid";
      const mergeBtn = document.createElement("button");
      mergeBtn.className = "pri-btn";
      mergeBtn.textContent = "批准合并";
      mergeBtn.onclick = async () => {
        try {
          await api(`/jobs/${j.id}/merge`, { method: "POST" });
          setToast(`已合并任务 #${j.id} 到当前分支`);
          await loadJobs();
        } catch (err) { setToast(`合并失败：${err.message}`); }
      };
      const discardBtn = document.createElement("button");
      discardBtn.className = "sec-btn";
      discardBtn.textContent = "丢弃清理";
      discardBtn.onclick = async () => {
        try {
          await api(`/jobs/${j.id}/discard`, { method: "POST" });
          setToast(`已丢弃并清理任务 #${j.id}`);
          await loadJobs();
        } catch (err) { setToast(`清理失败：${err.message}`); }
      };
      actions.appendChild(mergeBtn);
      actions.appendChild(discardBtn);
      card.appendChild(actions);
    } else {
      const traceBtn = document.createElement("button");
      traceBtn.className = "sec-btn";
      traceBtn.style.width = "100%";
      traceBtn.textContent = j.status === "running" ? "查看实时交互过程" : "查看交互过程";
      traceBtn.onclick = () => openJobDetail(j, "trace");
      card.appendChild(traceBtn);
    }

    if (j.status === "merged" && j.is_self_repo) {
      const actions = document.createElement("div");
      actions.className = "btn-grid";
      const restartBtn = document.createElement("button");
      restartBtn.className = "sec-btn";
      restartBtn.textContent = "重启生效";
      restartBtn.onclick = async () => {
        restartBtn.disabled = true;
        restartBtn.textContent = "重启中...";
        try {
          await api("/system/restart", { method: "POST" });
          setToast("后端正在重启，就绪后自动刷新界面...");
          await new Promise((r) => setTimeout(r, 1200));
          for (let i = 0; i < 25; i += 1) {
            try {
              const r = await fetch("/status", { cache: "no-store" });
              if (r.ok) { location.reload(); return; }
            } catch {}
            await new Promise((r) => setTimeout(r, 600));
          }
          restartBtn.disabled = false;
          restartBtn.textContent = "重启生效";
          setToast("重启超时，请手动刷新或重开窗口");
        } catch (err) {
          restartBtn.disabled = false;
          restartBtn.textContent = "重启生效";
          setToast(`重启失败：${err.message}`);
        }
      };
      actions.appendChild(restartBtn);
      card.appendChild(actions);
    }

    if (j.status === "pending_approval") {
      const actions = document.createElement("div");
      actions.className = "btn-grid";
      const approveBtn = document.createElement("button");
      approveBtn.className = "pri-btn";
      approveBtn.textContent = "批准执行";
      approveBtn.onclick = async () => {
        try {
          await api(`/jobs/${j.id}/approve`, { method: "POST" });
          setToast(`已批准任务 #${j.id}`);
          await loadJobs();
        } catch (err) { setToast(`批准失败：${err.message}`); }
      };
      const rejectBtn = document.createElement("button");
      rejectBtn.className = "sec-btn";
      rejectBtn.textContent = "拒绝";
      rejectBtn.onclick = async () => {
        try {
          await api(`/jobs/${j.id}/reject`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reason: "用户在网页拒绝" }),
          });
          setToast(`已拒绝任务 #${j.id}`);
          await loadJobs();
        } catch (err) { setToast(`拒绝失败：${err.message}`); }
      };
      actions.appendChild(approveBtn);
      actions.appendChild(rejectBtn);
      card.appendChild(actions);
    }
    box.appendChild(card);
  }
}


let activeDiffJob = null;
let parsedDiffFiles = [];
let selectedDiffFile = "";
let reviewContext = null;
let jobDetailTab = "diff"; // "trace" | "diff"
let activeJobTurns = [];
let activeJobHasDiff = false;
let activeJobDiffLoaded = false;
let diffViewMode = "split"; // "split" (旧|新并排) | "unified" (单栏) | "full" (完整原文件)
let lastDiffMode = "split";
let diffTreeCollapsed = false;
let diffFullscreen = false;
let reviewComments = [];
let renderedDiffRows = []; // [{ file, lineNum, code, el }]
let pendingSelectionAction = null;
let nextCommentId = 1;

function hideSelectionPop() {
  pendingSelectionAction = null;
  $("selectionPop").classList.add("hidden");
}

function showSelectionPop(rect, label, onClick) {
  const pop = $("selectionPop");
  pop.textContent = label;
  pendingSelectionAction = onClick;
  pop.classList.remove("hidden");
  const popW = pop.offsetWidth || 90;
  const left = Math.max(12, Math.min(window.innerWidth - popW - 12, rect.left + rect.width / 2 - popW / 2));
  const top = rect.top > 46 ? rect.top - 38 : rect.bottom + 8;
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
}

function updateInsertCommentsBtn() {
  const btn = $("btnInsertComments");
  if (!reviewComments.length) {
    btn.classList.add("hidden");
    return;
  }
  btn.textContent = `填入对话框（${reviewComments.length} 条代码评论）`;
  btn.classList.remove("hidden");
}

function clearInlineCommentEditor() {
  document.querySelectorAll(".diff-selected").forEach((el) => el.classList.remove("diff-selected"));
  document.querySelectorAll(".inline-comment-box").forEach((el) => el.remove());
}

function formatLineRange(startLine, endLine) {
  if (!startLine && !endLine) return "";
  return startLine === endLine ? `L${startLine}` : `L${startLine}-L${endLine}`;
}

function openInlineCommentBox(startIdx, endIdx, selectedSnippet = "") {
  clearInlineCommentEditor();
  const slice = renderedDiffRows.slice(startIdx, endIdx + 1);
  if (!slice.length) return;
  for (const r of slice) r.el.classList.add("diff-selected");

  const file = slice[0].file;
  const nums = slice.map((r) => r.lineNum).filter((n) => typeof n === "number" && n > 0);
  const startLine = nums.length ? Math.min(...nums) : 0;
  const endLine = nums.length ? Math.max(...nums) : startLine;
  const snippet = (selectedSnippet || "").trim() || slice.map((r) => r.code).join("\n");

  const box = document.createElement("div");
  box.className = "inline-comment-box";
  const head = document.createElement("div");
  head.className = "inline-comment-head";
  const rangeStr = formatLineRange(startLine, endLine);
  head.textContent = `引用 ${file}${rangeStr ? ` ${rangeStr}` : ""}`;

  const ta = document.createElement("textarea");
  ta.placeholder = "输入你对这段代码的疑问或修改意见（⌘/Ctrl+Enter 添加）...";

  const actions = document.createElement("div");
  actions.className = "inline-comment-actions";
  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "sec-btn";
  cancelBtn.textContent = "取消";
  cancelBtn.onclick = clearInlineCommentEditor;

  const addBtn = document.createElement("button");
  addBtn.type = "button";
  addBtn.className = "pri-btn";
  addBtn.textContent = "添加评论";
  const commit = () => {
    const text = ta.value.trim();
    if (!text) return;
    reviewComments.push({
      id: nextCommentId++,
      file,
      startLine,
      endLine,
      snippet,
      comment: text,
    });
    clearInlineCommentEditor();
    updateInsertCommentsBtn();
    selectDiffTarget(selectedDiffFile);
  };
  addBtn.onclick = commit;
  ta.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) {
      ev.preventDefault();
      commit();
    } else if (ev.key === "Escape") {
      clearInlineCommentEditor();
    }
  });

  actions.append(cancelBtn, addBtn);
  box.append(head, ta, actions);
  slice[slice.length - 1].el.after(box);
  ta.focus();
}

function handleTextSelectionPopup() {
  const sel = window.getSelection ? window.getSelection() : null;
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
    hideSelectionPop();
    return;
  }
  const text = sel.toString().trim();
  if (!text) {
    hideSelectionPop();
    return;
  }
  const range = sel.getRangeAt(0);
  const common = range.commonAncestorContainer.nodeType === 1
    ? range.commonAncestorContainer
    : range.commonAncestorContainer.parentElement;
  if (!common) {
    hideSelectionPop();
    return;
  }
  const rect = range.getBoundingClientRect();
  if (!rect || (rect.width === 0 && rect.height === 0)) {
    hideSelectionPop();
    return;
  }

  // 1) 代码区划选（并排 / 单栏 / 完整文件）
  const diffViewer = $("diffViewer");
  if (diffViewer && diffViewer.contains(common) && !common.closest(".inline-comment-box")) {
    const matchedIndices = [];
    for (let i = 0; i < renderedDiffRows.length; i += 1) {
      if (range.intersectsNode(renderedDiffRows[i].el)) {
        matchedIndices.push(i);
      }
    }
    if (matchedIndices.length) {
      const startIdx = matchedIndices[0];
      const file = renderedDiffRows[startIdx].file;
      let endIdx = startIdx;
      for (const idx of matchedIndices) {
        if (renderedDiffRows[idx].file === file) endIdx = idx;
      }
      showSelectionPop(rect, "引用评论", () => {
        hideSelectionPop();
        sel.removeAllRanges();
        openInlineCommentBox(startIdx, endIdx, text);
      });
      return;
    }
  }

  // 2) 对话内容或任务交互记录划选
  const msgList = $("messageList");
  const traceView = $("jobTraceView");
  if ((msgList && msgList.contains(common)) || (traceView && traceView.contains(common))) {
    const fromTrace = Boolean(traceView && traceView.contains(common) && activeDiffJob);
    showSelectionPop(rect, "引用回复", () => {
      hideSelectionPop();
      sel.removeAllRanges();
      const quoted = text.split("\n").slice(0, 10).map((l) => `> ${l}`).join("\n");
      const prefix = fromTrace ? `[任务 #${activeDiffJob.id}]\n` : "";
      const input = $("composerInput");
      input.value = input.value.trim() ? `${input.value.trim()}\n\n${prefix}${quoted}\n` : `${prefix}${quoted}\n`;
      input.focus();
      setToast("已引用所选内容，可继续输入回复");
    });
    return;
  }

  hideSelectionPop();
}

$("selectionPop").addEventListener("mousedown", (ev) => {
  ev.preventDefault();
  ev.stopPropagation();
});
$("selectionPop").addEventListener("click", (ev) => {
  ev.stopPropagation();
  const fn = pendingSelectionAction;
  if (fn) fn();
});
document.addEventListener("mouseup", () => {
  setTimeout(handleTextSelectionPopup, 10);
});
document.addEventListener("mousedown", (ev) => {
  if (ev.target !== $("selectionPop")) hideSelectionPop();
});

function appendSavedCommentsAfter(container, file, lineNum) {
  if (!lineNum) return;
  const matched = reviewComments.filter((c) => c.file === file && c.endLine === lineNum);
  for (const c of matched) {
    const item = document.createElement("div");
    item.className = "inline-comment-saved";
    const text = document.createElement("span");
    const rangeStr = formatLineRange(c.startLine, c.endLine);
    text.textContent = `${rangeStr ? `[${rangeStr}] ` : ""}${c.comment}`;
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.title = "删除该条评论";
    delBtn.textContent = "×";
    delBtn.onclick = (ev) => {
      ev.stopPropagation();
      reviewComments = reviewComments.filter((x) => x.id !== c.id);
      updateInsertCommentsBtn();
      selectDiffTarget(selectedDiffFile);
    };
    item.append(text, delBtn);
    container.appendChild(item);
  }
}

function setDiffFullscreen(enabled) {
  diffFullscreen = Boolean(enabled);
  $("inspector").classList.toggle("diff-fullscreen", diffFullscreen);
  $("btnToggleDiffFull").textContent = diffFullscreen ? "退出全屏" : "全屏";
}

function updateReviewContextBanner() {
  const banner = $("reviewCtxBanner");
  if (!reviewContext) {
    banner.classList.add("hidden");
    return;
  }
  const filePart = reviewContext.file ? ` · ${reviewContext.file}` : " · 全部改动";
  $("reviewCtxText").textContent = `正在审查任务 #${reviewContext.job_id}${filePart}（直接发消息问氢仔即可）`;
  banner.classList.remove("hidden");
}

function setReviewContext(job, filePath) {
  if (!job) {
    reviewContext = null;
  } else {
    reviewContext = {
      job_id: job.id,
      branch_name: job.branch_name || "",
      file: filePath || "",
    };
  }
  updateReviewContextBanner();
}

function closeSideDiff() {
  activeDiffJob = null;
  parsedDiffFiles = [];
  selectedDiffFile = "";
  activeJobTurns = [];
  activeJobHasDiff = false;
  activeJobDiffLoaded = false;
  reviewComments = [];
  clearInlineCommentEditor();
  updateInsertCommentsBtn();
  setDiffFullscreen(false);
  setReviewContext(null, "");
  $("jobDiffView").classList.add("hidden");
  $("jobListWrap").classList.remove("hidden");
  $("inspector").classList.remove("diff-wide");
  $("inspector").style.width = "";
}

function parseDiffByFile(rawDiff) {
  const text = (rawDiff || "").trim();
  if (!text) return [];
  const sections = text.split(/(?=^diff --git )/m).filter((s) => s.trim());
  return sections.map((sec) => {
    const lines = sec.split("\n");
    const m = lines[0].match(/^diff --git a\/(.+?) b\/(.+)$/);
    const path = m ? m[2] : lines[0];
    let added = 0;
    let deleted = 0;
    for (const line of lines) {
      if (line.startsWith("+") && !line.startsWith("+++ ")) added += 1;
      else if (line.startsWith("-") && !line.startsWith("--- ")) deleted += 1;
    }
    return { path, added, deleted, raw: sec };
  });
}


function renderSplitDiff(rawDiff) {
  const viewer = $("diffViewer");
  viewer.innerHTML = "";
  renderedDiffRows = [];
  hideSelectionPop();
  const text = (rawDiff || "").trim();
  if (!text) {
    const empty = document.createElement("div");
    empty.className = "diff-line";
    empty.textContent = "（暂无代码改动）";
    viewer.appendChild(empty);
    return;
  }

  const table = document.createElement("div");
  table.className = "diff-sbs-table";
  const head = document.createElement("div");
  head.className = "diff-sbs-head";
  head.innerHTML = "<span></span><span>旧代码（划选代码可引用评论）</span><span></span><span>新代码（修改后）</span>";
  table.appendChild(head);

  const lines = text.split("\n");
  let curFile = selectedDiffFile || "";
  let oldLn = 0;
  let newLn = 0;
  let i = 0;

  const appendPair = (lNum, lText, lCls, rNum, rText, rCls) => {
    const row = document.createElement("div");
    row.className = "diff-sbs-row";
    const c1 = document.createElement("span");
    c1.className = "diff-ln" + (lCls ? ` ${lCls}` : "");
    c1.textContent = lNum || "";
    const c2 = document.createElement("span");
    c2.className = "diff-code split-mid" + (lCls ? ` ${lCls}` : "");
    c2.innerHTML = highlightCodeHTML(lText);
    const c3 = document.createElement("span");
    c3.className = "diff-ln" + (rCls ? ` ${rCls}` : "");
    c3.textContent = rNum || "";
    const c4 = document.createElement("span");
    c4.className = "diff-code" + (rCls ? ` ${rCls}` : "");
    c4.innerHTML = highlightCodeHTML(rText);
    row.append(c1, c2, c3, c4);

    const anchorNum = rNum || lNum || 0;
    const codeText = rText !== "" ? rText : lText;
    renderedDiffRows.push({ file: curFile, lineNum: anchorNum, code: codeText, el: row });
    table.appendChild(row);
    appendSavedCommentsAfter(table, curFile, anchorNum);
  };

  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("diff --git ")) {
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      curFile = m ? m[2] : line;
      const hdr = document.createElement("div");
      hdr.className = "diff-file";
      hdr.textContent = curFile;
      table.appendChild(hdr);
      i += 1;
      continue;
    }
    if (line.startsWith("index ") || line.startsWith("--- ") || line.startsWith("+++ ") || line.startsWith("new file ") || line.startsWith("deleted file ")) {
      i += 1;
      continue;
    }
    if (line.startsWith("@@")) {
      const hm = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hm) {
        oldLn = parseInt(hm[1], 10);
        newLn = parseInt(hm[2], 10);
      }
      const hunk = document.createElement("div");
      hunk.className = "diff-hunk";
      hunk.textContent = line;
      table.appendChild(hunk);
      i += 1;
      continue;
    }
    if (line.startsWith("-") || line.startsWith("+")) {
      const dels = [];
      const adds = [];
      while (i < lines.length && lines[i].startsWith("-") && !lines[i].startsWith("--- ")) {
        dels.push({ num: oldLn++, text: lines[i].slice(1) });
        i += 1;
      }
      while (i < lines.length && lines[i].startsWith("+") && !lines[i].startsWith("+++ ")) {
        adds.push({ num: newLn++, text: lines[i].slice(1) });
        i += 1;
      }
      const count = Math.max(dels.length, adds.length);
      for (let k = 0; k < count; k += 1) {
        const d = dels[k];
        const a = adds[k];
        appendPair(
          d ? d.num : "", d ? d.text : "", d ? "diff-del" : "empty",
          a ? a.num : "", a ? a.text : "", a ? "diff-add" : "empty",
        );
      }
      continue;
    }
    if (line.startsWith(" ")) {
      const content = line.slice(1);
      appendPair(oldLn++, content, "", newLn++, content, "");
    }
    i += 1;
  }
  viewer.appendChild(table);
}

function renderColoredDiff(rawDiff) {
  if (diffViewMode === "split") {
    renderSplitDiff(rawDiff);
    return;
  }
  const viewer = $("diffViewer");
  viewer.innerHTML = "";
  renderedDiffRows = [];
  hideSelectionPop();
  const text = (rawDiff || "").trim();
  if (!text) {
    const empty = document.createElement("div");
    empty.className = "diff-line";
    empty.textContent = "（暂无代码改动）";
    viewer.appendChild(empty);
    return;
  }
  let curFile = selectedDiffFile || "";
  let oldLn = 0;
  let newLn = 0;
  for (const line of text.split("\n")) {
    const div = document.createElement("div");
    let cls = "diff-line";
    let selectableNum = 0;
    if (line.startsWith("diff --git ")) {
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      curFile = m ? m[2] : line;
      cls += " diff-file";
    } else if (line.startsWith("+++ ") || line.startsWith("--- ")) {
      cls += " diff-file";
    } else if (line.startsWith("@@")) {
      const hm = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hm) {
        oldLn = parseInt(hm[1], 10);
        newLn = parseInt(hm[2], 10);
      }
      cls += " diff-hunk";
    } else if (line.startsWith("+")) {
      cls += " diff-add diff-selectable";
      selectableNum = newLn++;
    } else if (line.startsWith("-")) {
      cls += " diff-del diff-selectable";
      selectableNum = oldLn++;
    } else if (line.startsWith(" ")) {
      cls += " diff-selectable";
      oldLn += 1;
      selectableNum = newLn++;
    }
    div.className = cls;
    if (selectableNum > 0) {
      const prefix = line.slice(0, 1);
      div.innerHTML = `<span>${prefix}</span>${highlightCodeHTML(line.slice(1))}`;
    } else {
      div.textContent = line;
    }
    viewer.appendChild(div);
    if (selectableNum > 0) {
      renderedDiffRows.push({ file: curFile, lineNum: selectableNum, code: line.slice(1), el: div });
      appendSavedCommentsAfter(viewer, curFile, selectableNum);
    }
  }
}

const collapsedDiffDirs = new Set();


async function renderFullFileView(filePath) {
  const viewer = $("diffViewer");
  viewer.innerHTML = "";
  renderedDiffRows = [];
  hideSelectionPop();
  if (!activeDiffJob || !filePath) {
    const empty = document.createElement("div");
    empty.className = "diff-line";
    empty.textContent = "请先在左侧文件树选择一个具体文件以查看完整源码。";
    viewer.appendChild(empty);
    return;
  }
  const loading = document.createElement("div");
  loading.className = "diff-line";
  loading.textContent = `正在加载完整文件 ${filePath}...`;
  viewer.appendChild(loading);
  try {
    const data = await api(`/jobs/${activeDiffJob.id}/file?path=${encodeURIComponent(filePath)}`);
    viewer.innerHTML = "";
    const hdr = document.createElement("div");
    hdr.className = "diff-file";
    hdr.textContent = `${data.path}（完整源码 · 共 ${data.total_lines} 行，划选代码可引用评论${data.truncated ? " · 已截断" : ""}）`;
    viewer.appendChild(hdr);
    const lines = (data.content || "").split("\n");
    for (let idx = 0; idx < lines.length; idx += 1) {
      const ln = idx + 1;
      const row = document.createElement("div");
      row.className = "diff-full-row";
      const c1 = document.createElement("span");
      c1.className = "diff-ln";
      c1.textContent = String(ln);
      const c2 = document.createElement("span");
      c2.className = "diff-code";
      c2.innerHTML = highlightCodeHTML(lines[idx]);
      row.append(c1, c2);
      renderedDiffRows.push({ file: filePath, lineNum: ln, code: lines[idx], el: row });
      viewer.appendChild(row);
      appendSavedCommentsAfter(viewer, filePath, ln);
    }
  } catch (err) {
    viewer.innerHTML = "";
    const errEl = document.createElement("div");
    errEl.className = "diff-line";
    errEl.textContent = `无法读取文件：${err.message}`;
    viewer.appendChild(errEl);
  }
}

function selectDiffTarget(filePath) {
  selectedDiffFile = filePath;
  setReviewContext(activeDiffJob, filePath);
  renderDiffFileList();
  if (diffViewMode === "full") {
    if (!filePath && parsedDiffFiles.length) {
      selectedDiffFile = parsedDiffFiles[0].path;
      setReviewContext(activeDiffJob, selectedDiffFile);
      renderDiffFileList();
    }
    renderFullFileView(selectedDiffFile);
    return;
  }
  if (!filePath) {
    renderColoredDiff(parsedDiffFiles.map((f) => f.raw).join("\n"));
  } else {
    const hit = parsedDiffFiles.find((f) => f.path === filePath);
    renderColoredDiff(hit ? hit.raw : "");
  }
}

function renderDiffFileList() {
  const list = $("diffFileList");
  list.innerHTML = "";
  if (!parsedDiffFiles.length) return;

  const makeStats = (added, deleted) => {
    const wrap = document.createElement("span");
    wrap.className = "tree-stats";
    if (added > 0) {
      const a = document.createElement("span");
      a.className = "stat-add";
      a.textContent = `+${added}`;
      wrap.appendChild(a);
    }
    if (deleted > 0) {
      const d = document.createElement("span");
      d.className = "stat-del";
      d.textContent = `-${deleted}`;
      wrap.appendChild(d);
    }
    return wrap;
  };

  if (parsedDiffFiles.length > 1) {
    const totalAdd = parsedDiffFiles.reduce((s, f) => s + f.added, 0);
    const totalDel = parsedDiffFiles.reduce((s, f) => s + f.deleted, 0);
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "tree-row" + (selectedDiffFile === "" ? " active" : "");
    const nameEl = document.createElement("span");
    nameEl.className = "tree-name";
    nameEl.textContent = `全部改动（${parsedDiffFiles.length} 个文件）`;
    allBtn.appendChild(nameEl);
    allBtn.appendChild(makeStats(totalAdd, totalDel));
    allBtn.onclick = () => selectDiffTarget("");
    list.appendChild(allBtn);
  }

  const tree = buildFileTree(parsedDiffFiles);
  const renderNode = (node, depth) => {
    for (const dir of node.dirs) {
      const isCollapsed = collapsedDiffDirs.has(dir.fullPath);
      const dirBtn = document.createElement("button");
      dirBtn.type = "button";
      dirBtn.className = "tree-row dir";
      dirBtn.style.paddingLeft = `${8 + depth * 14}px`;
      const nameEl = document.createElement("span");
      nameEl.className = "tree-name";
      nameEl.textContent = `${isCollapsed ? "▸" : "▾"} ${dir.label}/`;
      dirBtn.appendChild(nameEl);
      dirBtn.onclick = () => {
        if (isCollapsed) collapsedDiffDirs.delete(dir.fullPath);
        else collapsedDiffDirs.add(dir.fullPath);
        renderDiffFileList();
      };
      list.appendChild(dirBtn);
      if (!isCollapsed) renderNode(dir, depth + 1);
    }
    for (const f of node.files) {
      const fileBtn = document.createElement("button");
      fileBtn.type = "button";
      fileBtn.className = "tree-row" + (selectedDiffFile === f.path ? " active" : "");
      fileBtn.style.paddingLeft = `${8 + depth * 14}px`;
      const nameEl = document.createElement("span");
      nameEl.className = "tree-name";
      nameEl.textContent = f.basename;
      fileBtn.appendChild(nameEl);
      fileBtn.appendChild(makeStats(f.added, f.deleted));
      fileBtn.onclick = () => selectDiffTarget(f.path);
      list.appendChild(fileBtn);
    }
  };
  renderNode(tree, 0);
}

function summarizeToolSteps(steps) {
  const counts = {};
  for (const s of steps) {
    const name = s.tool || "tool";
    counts[name] = (counts[name] || 0) + 1;
  }
  const parts = Object.entries(counts).map(([k, v]) => (v > 1 ? `${k} ×${v}` : k));
  return `内部工具调用（${steps.length}）：${parts.join(" · ")}`;
}

function renderJobTrace() {
  const box = $("jobTraceView");
  box.innerHTML = "";
  const agentName = activeDiffJob ? activeDiffJob.agent : "worker";
  $("btnJobSubTrace").textContent = activeJobTurns.length
    ? `交互过程（${activeJobTurns.length} 轮）`
    : "交互过程";

  if (!activeJobTurns.length) {
    const empty = document.createElement("div");
    empty.className = "empty-mini";
    empty.textContent = "暂无交互记录";
    box.appendChild(empty);
    return;
  }

  for (const turn of activeJobTurns) {
    const card = document.createElement("div");
    card.className = "trace-turn";

    const head = document.createElement("div");
    head.className = "trace-turn-head";
    const left = document.createElement("span");
    left.style.fontWeight = "600";
    left.textContent = `第 ${turn.round || 1} 轮`;
    const meta = JOB_STATUS_META[turn.status] || { label: turn.status || "", cls: "pill-muted" };
    const right = document.createElement("span");
    right.style.display = "inline-flex";
    right.style.alignItems = "center";
    right.style.gap = "6px";
    if (turn.started_at) {
      const tm = document.createElement("span");
      tm.className = "tabular";
      tm.textContent = formatLocalTime(turn.started_at);
      right.appendChild(tm);
    }
    if (meta.label) {
      const pill = document.createElement("span");
      pill.className = meta.cls;
      pill.textContent = meta.label;
      right.appendChild(pill);
    }
    head.append(left, right);
    card.appendChild(head);

    if (turn.prompt) {
      const hostMsg = document.createElement("div");
      hostMsg.className = "trace-msg from-host";
      const role = document.createElement("div");
      role.className = "trace-role";
      role.textContent = `氢仔 → ${agentName}`;
      const body = document.createElement("div");
      body.className = "md-body";
      body.innerHTML = renderMarkdownHTML(turn.prompt);
      hostMsg.append(role, body);
      card.appendChild(hostMsg);
    }

    const steps = Array.isArray(turn.steps) ? turn.steps : [];
    if (steps.length) {
      const details = document.createElement("details");
      details.className = "trace-tools";
      if (turn.status === "running") details.open = true;
      const sum = document.createElement("summary");
      sum.textContent = summarizeToolSteps(steps);
      details.appendChild(sum);
      const list = document.createElement("div");
      list.className = "trace-step-list";
      for (const s of steps) {
        const row = document.createElement("div");
        row.className = "trace-step";
        const sHead = document.createElement("div");
        sHead.className = "trace-step-head";
        const tag = document.createElement("span");
        tag.className = "trace-tool-tag" + (s.is_error ? " err" : "");
        tag.textContent = s.tool || "tool";
        const sSum = document.createElement("span");
        sSum.className = "trace-step-summary";
        sSum.textContent = s.summary || "";
        sHead.append(tag, sSum);
        row.appendChild(sHead);
        if (s.output) {
          const out = document.createElement("pre");
          out.className = "trace-step-out";
          out.textContent = s.output;
          row.appendChild(out);
        }
        list.appendChild(row);
      }
      details.appendChild(list);
      card.appendChild(details);
    }

    if (turn.reply) {
      const wMsg = document.createElement("div");
      wMsg.className = "trace-msg from-worker";
      const role = document.createElement("div");
      role.className = "trace-role";
      role.textContent = `${agentName} 回复`;
      const body = document.createElement("div");
      body.className = "md-body";
      body.innerHTML = renderMarkdownHTML(turn.reply);
      wMsg.append(role, body);
      card.appendChild(wMsg);
    } else if (turn.status === "running") {
      const waitEl = document.createElement("div");
      waitEl.className = "thinking-bubble";
      waitEl.innerHTML = `<span>${agentName} 执行中…</span><span class="thinking-dots"><span></span><span></span><span></span></span>`;
      card.appendChild(waitEl);
    }

    if (turn.error) {
      const errMsg = document.createElement("div");
      errMsg.className = "trace-msg is-error";
      errMsg.textContent = `错误：${turn.error}`;
      card.appendChild(errMsg);
    }

    if (turn.diff_summary) {
      const diffDet = document.createElement("details");
      diffDet.className = "trace-tools";
      const diffSum = document.createElement("summary");
      diffSum.textContent = "本轮改动摘要";
      const pre = document.createElement("pre");
      pre.className = "trace-step-out";
      pre.textContent = turn.diff_summary;
      diffDet.append(diffSum, pre);
      card.appendChild(diffDet);
    }

    box.appendChild(card);
  }
}

function handleWorkerTraceEvent(ev) {
  if (!activeDiffJob || Number(activeDiffJob.id) !== Number(ev.job_id)) return;
  const roundNum = Number(ev.round || 1);
  let turn = activeJobTurns.find((t) => Number(t.round) === roundNum);
  if (ev.event === "round_start") {
    if (!turn) {
      turn = {
        round: roundNum,
        prompt: ev.prompt || "",
        steps: [],
        reply: "",
        error: "",
        diff_summary: "",
        status: "running",
        started_at: ev.started_at || "",
        finished_at: "",
      };
      activeJobTurns.push(turn);
    } else {
      turn.status = "running";
      if (ev.prompt) turn.prompt = ev.prompt;
    }
  } else if (ev.event === "tool_use" || ev.event === "tool_result") {
    if (!turn) {
      turn = { round: roundNum, prompt: "", steps: [], reply: "", error: "", diff_summary: "", status: "running" };
      activeJobTurns.push(turn);
    }
    if (!Array.isArray(turn.steps)) turn.steps = [];
    const step = ev.step || {};
    const idx = step.id ? turn.steps.findIndex((x) => x.id === step.id) : -1;
    if (idx >= 0) turn.steps[idx] = step;
    else turn.steps.push(step);
  } else if (ev.event === "round_end") {
    if (!turn) {
      turn = { round: roundNum, prompt: "", steps: [], reply: "", error: "", diff_summary: "", status: ev.status || "succeeded" };
      activeJobTurns.push(turn);
    }
    turn.status = ev.status || "succeeded";
    if (typeof ev.reply === "string") turn.reply = ev.reply;
    if (typeof ev.error === "string") turn.error = ev.error;
    if (typeof ev.diff_summary === "string") turn.diff_summary = ev.diff_summary;
    if (ev.finished_at) turn.finished_at = ev.finished_at;
    activeJobDiffLoaded = false;
    if (ev.status === "succeeded" && activeDiffJob.branch_name) {
      activeJobHasDiff = true;
      $("diffMergeActions").classList.remove("hidden");
    }
    if (jobDetailTab === "diff" && activeJobHasDiff) {
      loadActiveJobDiff();
    }
  }
  renderJobTrace();
}

async function loadActiveJobDiff() {
  if (!activeDiffJob) return;
  const job = activeDiffJob;
  $("diffModalMeta").textContent = "正在拉取完整 git diff...";
  $("diffFileList").innerHTML = "";
  $("diffViewer").innerHTML = "";
  try {
    const data = await api(`/jobs/${job.id}/diff?max_chars=30000`);
    if (!activeDiffJob || activeDiffJob.id !== job.id) return;
    activeJobDiffLoaded = true;
    const commits = data.commits ? `提交：${data.commits.split("\n").join(" | ")}` : "提交：无";
    $("diffModalMeta").textContent = `分支：${data.branch_name} · 第 ${data.rounds} 轮 · ${commits}${data.truncated ? "（内容较长已截断）" : ""}`;
    parsedDiffFiles = parseDiffByFile(data.diff);
    if (parsedDiffFiles.length) {
      selectedDiffFile = parsedDiffFiles[0].path;
      setReviewContext(job, selectedDiffFile);
      renderDiffFileList();
      renderColoredDiff(parsedDiffFiles[0].raw);
    } else {
      renderColoredDiff(data.diff);
    }
  } catch (err) {
    if (!activeDiffJob || activeDiffJob.id !== job.id) return;
    $("diffModalMeta").textContent = `代码分支暂不可用（可能已合并或清理）：${err.message}`;
  }
}

function setJobDetailTab(tab) {
  jobDetailTab = tab === "trace" ? "trace" : "diff";
  const isTrace = jobDetailTab === "trace";
  $("btnJobSubTrace").classList.toggle("active", isTrace);
  $("btnJobSubDiff").classList.toggle("active", !isTrace);
  $("jobTraceView").classList.toggle("hidden", !isTrace);
  $("diffWorkspace").classList.toggle("hidden", isTrace);
  $("btnToggleDiffTree").classList.toggle("hidden", isTrace);
  $("btnToggleFullFile").classList.toggle("hidden", isTrace);
  $("btnToggleDiffMode").classList.toggle("hidden", isTrace);
  if (isTrace) {
    $("btnInsertComments").classList.add("hidden");
    renderJobTrace();
  } else {
    updateInsertCommentsBtn();
    if (!activeJobDiffLoaded) {
      loadActiveJobDiff();
    }
  }
}

async function openJobDetail(job, initialTab = "") {
  activeDiffJob = job;
  parsedDiffFiles = [];
  selectedDiffFile = "";
  activeJobTurns = [];
  activeJobHasDiff = Boolean(job.status === "succeeded" && job.branch_name);
  activeJobDiffLoaded = false;
  $("inspector").classList.remove("hidden");
  switchTab("jobs");
  $("jobListWrap").classList.add("hidden");
  $("jobDiffView").classList.remove("hidden");
  $("inspector").classList.add("diff-wide");
  $("diffModalTitle").textContent = job.title || job.branch_name || job.agent;
  $("diffModalMeta").textContent = `${job.agent} · 第 ${job.rounds || 1} 轮${job.branch_name ? ` · 分支：${job.branch_name}` : ""}`;
  $("diffMergeActions").classList.toggle("hidden", !activeJobHasDiff);
  setReviewContext(job, "");

  try {
    const conv = await api(`/jobs/${job.id}/conversation`);
    if (!activeDiffJob || activeDiffJob.id !== job.id) return;
    activeJobTurns = Array.isArray(conv.turns) ? conv.turns : [];
    activeJobHasDiff = Boolean(conv.has_diff);
    $("btnJobSubDiff").disabled = !activeJobHasDiff;
    $("btnJobSubDiff").style.opacity = activeJobHasDiff ? "" : "0.45";
  } catch (err) {
    if (!activeDiffJob || activeDiffJob.id !== job.id) return;
    $("diffModalMeta").textContent = `加载交互记录失败：${err.message}`;
  }

  const targetTab = initialTab
    ? (initialTab === "diff" && !activeJobHasDiff ? "trace" : initialTab)
    : (activeJobHasDiff ? "diff" : "trace");
  setJobDetailTab(targetTab);
}

async function openDiffModal(job) {
  return openJobDetail(job, "diff");
}

$("btnJobSubTrace").onclick = () => setJobDetailTab("trace");
$("btnJobSubDiff").onclick = () => {
  if (!activeJobHasDiff) return;
  setJobDetailTab("diff");
};

$("btnCloseDiff").onclick = closeSideDiff;
$("btnClearReviewCtx").onclick = () => setReviewContext(null, "");
$("btnToggleDiffTree").onclick = () => {
  diffTreeCollapsed = !diffTreeCollapsed;
  $("diffFileList").classList.toggle("collapsed", diffTreeCollapsed);
  $("btnToggleDiffTree").textContent = diffTreeCollapsed ? "展开文件树" : "收起文件树";
};
$("btnToggleFullFile").onclick = () => {
  if (diffViewMode === "full") {
    diffViewMode = lastDiffMode;
    $("btnToggleFullFile").textContent = "看完整文件";
  } else {
    lastDiffMode = diffViewMode;
    diffViewMode = "full";
    $("btnToggleFullFile").textContent = "返回 Diff";
  }
  selectDiffTarget(selectedDiffFile);
};
$("btnToggleDiffMode").onclick = () => {
  if (diffViewMode === "full") {
    diffViewMode = lastDiffMode;
    $("btnToggleFullFile").textContent = "看完整文件";
  }
  diffViewMode = diffViewMode === "split" ? "unified" : "split";
  lastDiffMode = diffViewMode;
  $("btnToggleDiffMode").textContent = diffViewMode === "split" ? "切换单栏" : "切换并排";
  selectDiffTarget(selectedDiffFile);
};
$("btnToggleDiffFull").onclick = () => setDiffFullscreen(!diffFullscreen);
$("btnInsertComments").onclick = () => {
  if (!reviewComments.length || !activeDiffJob) return;
  const branchPart = activeDiffJob.branch_name ? `（${activeDiffJob.branch_name}）` : "";
  const blocks = reviewComments.map((c, idx) => {
    const rangeStr = formatLineRange(c.startLine, c.endLine);
    const quoteLines = c.snippet
      .split("\n")
      .slice(0, 8)
      .map((l) => `> ${l}`)
      .join("\n");
    return `${idx + 1}. \`${c.file}\`${rangeStr ? ` ${rangeStr}` : ""}\n${quoteLines}\n意见：${c.comment}`;
  });
  const summary = `关于任务 #${activeDiffJob.id}${branchPart} 的代码审阅意见：\n\n${blocks.join("\n\n")}\n`;
  if (diffFullscreen) setDiffFullscreen(false);
  const input = $("composerInput");
  input.value = input.value.trim() ? `${input.value.trim()}\n\n${summary}` : summary;
  reviewComments = [];
  clearInlineCommentEditor();
  updateInsertCommentsBtn();
  selectDiffTarget(selectedDiffFile);
  input.focus();
  setToast("已将全部代码评论填入输入框，可补充总评后按回车发送给氢仔");
};
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && diffFullscreen) setDiffFullscreen(false);
});

// 拖拽调节右侧面板宽度（始终为中间对话框保留至少 420px）
(() => {
  const resizer = $("inspectorResizer");
  const inspector = $("inspector");
  let dragging = false;
  let startX = 0;
  let startW = 0;
  resizer.addEventListener("mousedown", (e) => {
    if (inspector.classList.contains("hidden") || diffFullscreen) return;
    dragging = true;
    startX = e.clientX;
    startW = inspector.getBoundingClientRect().width;
    resizer.classList.add("dragging");
    inspector.classList.add("resizing");
    document.body.style.userSelect = "none";
    document.body.style.cursor = "col-resize";
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const sidebarEl = document.querySelector(".sidebar");
    const sidebarW = sidebarEl ? sidebarEl.getBoundingClientRect().width : 0;
    const minW = 300;
    const maxW = Math.max(360, Math.min(760, Math.floor(window.innerWidth - sidebarW - 420)));
    const nextW = Math.min(maxW, Math.max(minW, startW + (startX - e.clientX)));
    inspector.style.width = `${nextW}px`;
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove("dragging");
    inspector.classList.remove("resizing");
    document.body.style.userSelect = "";
    document.body.style.cursor = "";
  });
})();
$("btnDiffMerge").onclick = async () => {
  if (!activeDiffJob) return;
  const jobId = activeDiffJob.id;
  try {
    await api(`/jobs/${jobId}/merge`, { method: "POST" });
    closeSideDiff();
    setToast(`已合并任务 #${jobId} 到当前分支`);
    await loadJobs();
  } catch (err) { setToast(`合并失败：${err.message}`); }
};
$("btnDiffDiscard").onclick = async () => {
  if (!activeDiffJob) return;
  const jobId = activeDiffJob.id;
  try {
    await api(`/jobs/${jobId}/discard`, { method: "POST" });
    closeSideDiff();
    setToast(`已丢弃并清理任务 #${jobId}`);
    await loadJobs();
  } catch (err) { setToast(`清理失败：${err.message}`); }
};

