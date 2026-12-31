/* 公共状态、HTTP 封装、格式化、Markdown 与文件树工具 */

const CHANNEL_LABELS = {
  web: "网页",
  wechat: "微信",
  qq: "QQ",
  email: "邮件",
  sandbox: "沙箱",
  system: "系统",
};

const state = {
  channel: "web",
  sessionId: "default",
  mode: "message",
  sessions: [],
  unread: {},
};

const $ = (id) => document.getElementById(id);
const scopedKey = (c, s) => `${c}:${s}`;
const channelLabel = (c) => CHANNEL_LABELS[c] || c;

function setToast(text) {
  $("statusToast").textContent = text;
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function formatLocalTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(11, 16);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}


async function api(url, opts = {}) {
  const resp = await fetch(url, opts);
  if (!resp.ok) {
    const detail = await resp.text();
    const err = new Error(`${resp.status} ${detail}`);
    err.status = resp.status;
    throw err;
  }
  return resp.json();
}

function renderEmptyIfNeeded() {
  const list = $("messageList");
  if (list.children.length > 0) return;
  const wrap = document.createElement("div");
  wrap.className = "empty-state";
  wrap.id = "emptyState";
  const t = document.createElement("div");
  t.className = "empty-title";
  t.textContent = "开始一段新对话";
  const s = document.createElement("div");
  s.textContent = "输入消息与生命体交流，切换「事件」模拟外部感知，或点击左下角附件上传数据到沙箱。";
  wrap.appendChild(t);
  wrap.appendChild(s);
  list.appendChild(wrap);
}

function copyTextToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
  }
  return Promise.resolve(fallbackCopy(text));
}

function fallbackCopy(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); } catch (_) {}
  ta.remove();
}

function renderInlineMd(raw) {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const parts = raw.split(/(`[^`]+`)/g);
  return parts.map((part) => {
    if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
      return `<code>${esc(part.slice(1, -1))}</code>`;
    }
    let s = esc(part);
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    return s;
  }).join("");
}

function renderMarkdownHTML(raw) {
  const text = String(raw || "").replace(/\r\n/g, "\n");
  const lines = text.split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      out.push(`<pre><code>${highlightCodeHTML(codeLines.join("\n"))}</code></pre>`);
      continue;
    }
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const hm = line.match(/^(#{1,3})\s+(.+)$/);
    if (hm) {
      const lvl = hm[1].length;
      out.push(`<h${lvl}>${renderInlineMd(hm[2])}</h${lvl}>`);
      i += 1;
      continue;
    }
    if (line.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].startsWith(">")) {
        qLines.push(renderInlineMd(lines[i].replace(/^>\s?/, "")));
        i += 1;
      }
      out.push(`<blockquote>${qLines.join("<br>")}</blockquote>`);
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    if (/^\s*[-*_]{3,}\s*$/.test(line)) {
      out.push("<hr style=\"border:none;border-top:1px solid var(--border);margin:8px 0;\">");
      i += 1;
      continue;
    }
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*\d+[.)]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith("```") &&
      !/^(#{1,3})\s+/.test(lines[i]) &&
      !lines[i].startsWith(">") &&
      !/^\s*[-*_]{3,}\s*$/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i])
    ) {
      pLines.push(renderInlineMd(lines[i]));
      i += 1;
    }
    out.push(`<p>${pLines.join("<br>")}</p>`);
  }
  return out.join("");
}

let mindActivity = { state: "idle", detail: "", channel: "", session_id: "" };


function highlightCodeHTML(raw) {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  if (!raw) return "";
  const tokenRe = /(#.*$|\/\/.*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|@[A-Za-z_]\w*|\b(?:def|class|return|import|from|as|if|elif|else|for|while|in|not|and|or|try|except|finally|with|async|await|yield|raise|pass|break|continue|lambda|True|False|None|const|let|var|function|export|default|new|null|true|false|func|package|type|struct|interface|go|defer|range|switch|case|select)\b|\b\d+(?:\.\d+)?\b)/gm;
  let out = "";
  let last = 0;
  for (const m of raw.matchAll(tokenRe)) {
    const idx = m.index || 0;
    out += esc(raw.slice(last, idx));
    const tok = m[0];
    let cls = "hl-kw";
    if (tok.startsWith("#") || tok.startsWith("//")) cls = "hl-com";
    else if (tok.startsWith('"') || tok.startsWith("'")) cls = "hl-str";
    else if (tok.startsWith("@")) cls = "hl-dec";
    else if (/^\d/.test(tok)) cls = "hl-num";
    out += `<span class="${cls}">${esc(tok)}</span>`;
    last = idx + tok.length;
  }
  out += esc(raw.slice(last));
  return out;
}


function buildFileTree(files) {
  const root = { name: "", fullPath: "", dirs: new Map(), files: [] };
  for (const f of files) {
    const parts = f.path.split("/").filter(Boolean);
    let node = root;
    let prefix = "";
    for (let i = 0; i < parts.length - 1; i += 1) {
      const seg = parts[i];
      prefix = prefix ? `${prefix}/${seg}` : seg;
      if (!node.dirs.has(seg)) {
        node.dirs.set(seg, { name: seg, fullPath: prefix, dirs: new Map(), files: [] });
      }
      node = node.dirs.get(seg);
    }
    node.files.push({ ...f, basename: parts[parts.length - 1] || f.path });
  }
  // 合并单子目录（如 src -> agent 显示为 src/agent）
  const compact = (node) => {
    const compactedDirs = [];
    for (const child of node.dirs.values()) {
      let cur = child;
      let label = cur.name;
      while (cur.dirs.size === 1 && cur.files.length === 0) {
        const next = cur.dirs.values().next().value;
        label += "/" + next.name;
        cur = next;
      }
      compactedDirs.push({
        label,
        fullPath: cur.fullPath,
        ...compact(cur),
      });
    }
    compactedDirs.sort((a, b) => a.label.localeCompare(b.label));
    node.files.sort((a, b) => a.basename.localeCompare(b.basename));
    return { dirs: compactedDirs, files: node.files };
  };
  return compact(root);
}

