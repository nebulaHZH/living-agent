/* 系统设置（模型/目录/企微）、人格档案、开机自启与启动引导 */

async function loadSettings() {
  const cfg = await api("/settings");
  const btn = $("btnOpenSettings");
  btn.classList.toggle("warn", !cfg.has_api_key);
  btn.textContent = cfg.has_api_key ? "模型设置" : "未配 Key";
  $("cfgApiKey").value = "";
  $("cfgApiKey").placeholder = cfg.has_api_key ? `已保存：${cfg.api_key_masked}（留空保持不变）` : "请输入 API Key";
  $("cfgBaseUrl").value = cfg.base_url || "";
  $("cfgModel").value = cfg.model || "gpt-4o-mini";
  $("cfgBrainModel").value = cfg.brain_model || "";
  $("cfgEmbedModel").value = cfg.embedding_model || "text-embedding-3-small";
  $("cfgEmbedBaseUrl").value = cfg.embedding_base_url || "";
  $("cfgEmbedApiKey").value = "";
  $("cfgEmbedApiKey").placeholder = cfg.has_embedding_api_key
    ? `已保存：${cfg.embedding_api_key_masked}（留空保持不变）`
    : "留空复用对话 API Key";
  $("cfgAllowedDirs").value = Array.isArray(cfg.allowed_project_dirs) ? cfg.allowed_project_dirs.join("\n") : "";
  $("cfgDailyTokenBudget").value = String(cfg.daily_token_budget || 500000);
  $("cfgHungryThresholdPct").value = String(cfg.hungry_threshold_pct || 20);
  $("cfgWecomBotId").value = cfg.wecom_bot_id || "";
  $("cfgWecomSecret").value = "";
  $("cfgWecomSecret").placeholder = cfg.has_wecom_bot_secret
    ? `已保存：${cfg.wecom_bot_secret_masked}（留空保持不变）`
    : "企微智能机器人 Secret";
  $("wecomStatus").textContent = cfg.wecom_running
    ? "企微桥运行中，修改后保存会自动重启桥。"
    : (cfg.wecom_bot_id && cfg.has_wecom_bot_secret
      ? "已配置但桥未运行（可能重连次数耗尽，或服务未以后台模式启动），请查看服务日志。"
      : "未配置：Bot ID 与 Secret 都填写后保存即启动。");
  const wecomBadge = $("wecomStatusBadge");
  if (wecomBadge) {
    wecomBadge.textContent = cfg.wecom_running ? "运行中" : (cfg.wecom_bot_id && cfg.has_wecom_bot_secret ? "未运行" : "未配置");
    wecomBadge.className = cfg.wecom_running ? "pill-sage" : "pill-muted";
  }
  const wecomDot = $("wecomTabDot");
  if (wecomDot) wecomDot.classList.toggle("on", Boolean(cfg.wecom_running));
  $("settingsKeyStatus").textContent = cfg.has_api_key
    ? `当前已保存密钥（${cfg.api_key_masked}），保存后立即生效无需重启。`
    : "尚未配置 API Key，保存后立即生效无需重启。";
}

async function openSettings() {
  await loadSettings().catch(() => {});
  $("settingsModal").classList.remove("hidden");
}


function switchSettingsTab(tab) {
  $("settingsTabModelBtn").classList.toggle("active", tab === "model");
  $("settingsTabDirsBtn").classList.toggle("active", tab === "dirs");
  $("settingsTabWecomBtn").classList.toggle("active", tab === "wecom");
  $("settingsPanelModel").classList.toggle("hidden", tab !== "model");
  $("settingsPanelDirs").classList.toggle("hidden", tab !== "dirs");
  $("settingsPanelWecom").classList.toggle("hidden", tab !== "wecom");
  $("settingsFootMain").classList.toggle("hidden", tab === "wecom");
  $("settingsFootWecom").classList.toggle("hidden", tab !== "wecom");
}
$("settingsTabModelBtn").onclick = () => switchSettingsTab("model");
$("settingsTabDirsBtn").onclick = () => switchSettingsTab("dirs");
$("settingsTabWecomBtn").onclick = () => switchSettingsTab("wecom");
$("settingsModal").addEventListener("click", (ev) => {
  if (ev.target === $("settingsModal")) $("settingsModal").classList.add("hidden");
});
$("btnOpenSettings").onclick = openSettings;
$("btnCloseSettings").onclick = () => $("settingsModal").classList.add("hidden");
$("btnSaveSettings").onclick = async () => {
  try {
    const payload = {
      base_url: $("cfgBaseUrl").value.trim(),
      model: $("cfgModel").value.trim(),
      brain_model: $("cfgBrainModel").value.trim(),
      embedding_base_url: $("cfgEmbedBaseUrl").value.trim(),
      embedding_model: $("cfgEmbedModel").value.trim(),
      allowed_project_dirs: $("cfgAllowedDirs").value
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean),
    };
    const budgetVal = parseInt($("cfgDailyTokenBudget").value, 10);
    if (Number.isFinite(budgetVal) && budgetVal >= 10000) payload.daily_token_budget = budgetVal;
    const hungryVal = parseInt($("cfgHungryThresholdPct").value, 10);
    if (Number.isFinite(hungryVal) && hungryVal >= 1 && hungryVal <= 80) payload.hungry_threshold_pct = hungryVal;
    const key = $("cfgApiKey").value.trim();
    if (key) payload.api_key = key;
    const embKey = $("cfgEmbedApiKey").value.trim();
    if (embKey) payload.embedding_api_key = embKey;
    await api("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    await loadSettings();
    $("settingsModal").classList.add("hidden");
    setToast("模型配置已保存并立即生效");
  } catch (err) {
    setToast(`保存失败：${err.message}`);
  }
};
async function postWecom(payload, okText) {
  try {
    await api("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    await loadSettings();
    setToast(okText);
  } catch (err) {
    setToast(`企业微信配置保存失败：${err.message}`);
  }
}
$("btnSaveWecom").onclick = () => {
  const payload = { wecom_bot_id: $("cfgWecomBotId").value.trim() };
  const secret = $("cfgWecomSecret").value.trim();
  if (secret) payload.wecom_bot_secret = secret;
  return postWecom(payload, "企业微信配置已保存，桥已按新凭据重启");
};
$("btnClearWecom").onclick = () => postWecom({ clear_wecom_bot_secret: true }, "已清除保存的企业微信 Secret");
$("btnClearKey").onclick = async () => {
  try {
    await api("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_api_key: true, clear_embedding_api_key: true }),
    });
    await loadSettings();
    setToast("已清除保存的 API Key");
  } catch (err) {
    setToast(`清除失败：${err.message}`);
  }
};

async function loadAutostart() {
  try {
    const res = await api("/desktop/autostart");
    const el = $("autostartToggle");
    el.checked = Boolean(res.enabled);
    el.disabled = !res.supported;
  } catch {}
}

$("autostartToggle").onchange = async (e) => {
  const enabled = Boolean(e.target.checked);
  try {
    const res = await api("/desktop/autostart", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    e.target.checked = Boolean(res.enabled);
    setToast(res.enabled ? "已开启 Windows 开机后台自启" : "已关闭开机后台自启");
  } catch (err) {
    e.target.checked = !enabled;
    setToast(`设置开机自启失败：${err.message}`);
  }
};

async function openPersonaModal() {
  try {
    const res = await api("/persona");
    $("personaTextarea").value = res.content || "";
  } catch {}
  $("personaModal").classList.remove("hidden");
}

$("btnOpenPersona").onclick = openPersonaModal;
$("btnClosePersona").onclick = () => $("personaModal").classList.add("hidden");
$("btnReloadPersona").onclick = openPersonaModal;
$("btnSavePersona").onclick = async () => {
  try {
    await api("/persona", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: $("personaTextarea").value }),
    });
    $("personaModal").classList.add("hidden");
    setToast("人格档案已保存，下一轮对话立即生效");
  } catch (err) {
    setToast(`保存人格档案失败：${err.message}`);
  }
};

Promise.all([loadSessions(), loadMessages(), loadStatus(), loadSandboxFiles(), loadJobs(), loadSettings(), loadAutostart()]).catch(() => {});
connectWS();
setInterval(() => Promise.all([loadStatus(), loadSandboxFiles(), loadJobs()]).catch(() => {}), 8000);
