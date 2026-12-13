import { AdminApi } from './api.js';
import { $, setStatus } from './dom.js';
import { formatDateTime, roleLabel } from './format.js';
import { AuditView } from './views/audit.js';
import { renderDashboard } from './views/dashboard.js';
import { DeviceView } from './views/devices.js';
import { LlmForm } from './views/llm-form.js';
import { PromptForm } from './views/prompt-form.js';
import { SessionDetailView } from './views/session-detail.js';
import { SessionsView } from './views/sessions.js';
import { VoiceForm } from './views/voice-form.js';
import { VoicePreview } from './views/voice-preview.js';
import { initTheme } from './theme.js';

initTheme();

const api = new AdminApi();
const llmForm = new LlmForm();
const voiceForm = new VoiceForm();
const promptForm = new PromptForm();
const preview = new VoicePreview();
const devicesView = new DeviceView(api, handleError);
const sessionsView = new SessionsView(api, handleError);
const sessionDetail = new SessionDetailView(api, handleError);
const auditView = new AuditView(api, handleError);

/** Views served under /admin/<view>. Keep in sync with the server routes. */
const VIEWS = new Set([
  'overview',
  'devices',
  'llm',
  'voice',
  'prompt',
  'sessions',
  'audit',
  'account',
]);
const DEFAULT_VIEW = 'overview';

/** Last payload returned by GET /admin/api/settings. */
let current = null;
let currentUser = null;
let justLoggedIn = false;

function appStatus(text, kind = '') {
  setStatus(text, kind);
}

function loginStatus(text, kind = '') {
  setStatus(text, kind, 'loginStatus');
}

function setupStatus(text, kind = '') {
  setStatus(text, kind, 'setupStatus');
}

function panelStatus(id, text, kind = '') {
  setStatus(text, kind, id);
}

function handleError(error) {
  if (error.status === 401) {
    if (justLoggedIn) {
      justLoggedIn = false;
      showLogin(
        '登录请求成功了，但浏览器没有保存登录 Cookie。请检查：① 浏览器允许 Cookie；' +
          '② 登录和访问使用同一地址；③ HTTP 访问时反向代理不要发送 ' +
          'X-Forwarded-Proto: https（可在 .env 设 ADMIN_COOKIE_SECURE=never）。',
        'err',
      );
      return;
    }
    showLogin('登录已过期，请重新登录。');
    return;
  }
  appStatus(error.message, 'err');
}

function showLogin(message = '请输入管理员账号和密码。', kind = '') {
  currentUser = null;
  current = null;
  justLoggedIn = false;
  $('appView').hidden = true;
  $('setupView').hidden = true;
  $('userBar').hidden = true;
  $('loginView').hidden = false;
  $('loginPass').value = '';
  $('loginBtn').disabled = false;
  loginStatus(message, kind);
}

function showSetup(status) {
  currentUser = null;
  $('appView').hidden = true;
  $('loginView').hidden = true;
  $('userBar').hidden = true;
  $('setupView').hidden = false;
  $('setupTokenRow').hidden = !status.setup_requires_token;
  $('setupBtn').disabled = false;
  setupStatus('请创建第一个管理员账号。');
}

function showApp(user) {
  currentUser = user;
  $('loginView').hidden = true;
  $('setupView').hidden = true;
  $('appView').hidden = false;
  $('userBar').hidden = false;
  $('currentUser').textContent =
    (user.display_name || user.username) + ' · ' + roleLabel(user.role);
  $('headerSub').textContent = user.legacy_token
    ? '旧版 Token 登录 · 建议创建正式账号'
    : '设备 · AI 配置 · 会话 · 审计';

  if (user.must_change_password) {
    navigate('/admin/account', { replace: true });
    return;
  }
  renderRoute();
}

/* ---------- Routing ---------- */

function routePath(view, sessionId) {
  if (view === 'sessions' && sessionId) return `/admin/sessions/${sessionId}`;
  return `/admin/${view}`;
}

/** Parse the current location into { view, sessionId, valid }. */
function parseLocation() {
  const path = location.pathname.replace(/\/+$/, '') || '/admin';
  const match = path.match(/^\/admin(?:\/([^/]+))?(?:\/([^/]+))?$/);
  if (!match) return { view: DEFAULT_VIEW, sessionId: null, valid: false };

  const [, first, second] = match;
  if (!first) {
    return { view: DEFAULT_VIEW, sessionId: null, valid: true, canonical: true };
  }
  if (first === 'sessions' && second) {
    if (!/^\d+$/.test(second)) return { view: 'sessions', sessionId: null, valid: false };
    return { view: 'session', sessionId: Number(second), valid: true };
  }
  if (second) return { view: DEFAULT_VIEW, sessionId: null, valid: false };
  if (!VIEWS.has(first)) return { view: DEFAULT_VIEW, sessionId: null, valid: false };
  return { view: first, sessionId: null, valid: true };
}

/** Navigate without a full page load (used by links, login and 401 redirects). */
function navigate(path, { replace = false } = {}) {
  const target = path || routePath(DEFAULT_VIEW);
  if (target !== location.pathname + location.search) {
    const method = replace ? 'replaceState' : 'pushState';
    history[method]({ path: target }, '', target);
  }
  renderRoute();
}

async function renderRoute() {
  if (!currentUser) return;

  const route = parseLocation();
  if (!route.valid) {
    navigate(routePath(DEFAULT_VIEW), { replace: true });
    return;
  }
  if (route.canonical) {
    // /admin has no view segment; give the overview a stable address.
    navigate(routePath(DEFAULT_VIEW), { replace: true });
    return;
  }

  const active = route.view === 'session' ? 'sessions' : route.view;
  for (const tab of document.querySelectorAll('.tab')) {
    const isActive = tab.dataset.tab === active;
    tab.classList.toggle('active', isActive);
    if (isActive) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  const panelId = 'panel-' + route.view;
  for (const panel of document.querySelectorAll('.panel')) {
    panel.hidden = panel.id !== panelId;
  }

  if (route.view === DEFAULT_VIEW) await loadDashboard();
  else if (route.view === 'devices') await devicesView.load();
  else if (route.view === 'llm' || route.view === 'voice' || route.view === 'prompt') {
    if (!current) await loadSettings(route.view + 'Status');
  } else if (route.view === 'sessions') await sessionsView.load(0);
  else if (route.view === 'session') {
    await sessionDetail.load(route.sessionId);
  } else if (route.view === 'audit') await auditView.load(0);
  else if (route.view === 'account') renderAccount();

  window.scrollTo(0, 0);
}

async function loadDashboard() {
  appStatus('正在读取概览...', 'busy');
  try {
    renderDashboard(await api.dashboard());
    justLoggedIn = false;
    appStatus('');
  } catch (error) {
    handleError(error);
  }
}

async function loadSettings(statusId = 'llmStatus') {
  panelStatus(statusId, '正在读取设置...', 'busy');
  try {
    current = await api.fetchSettings();
    llmForm.render(current);
    voiceForm.render(current);
    promptForm.render(current);
    panelStatus(statusId, '已加载当前设置。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus(statusId, error.message, 'err');
  }
}

function renderAccount() {
  const container = $('accountInfo');
  container.innerHTML = '';
  if (!currentUser) return;

  const rows = [
    ['用户名', currentUser.username],
    ['角色', roleLabel(currentUser.role)],
    ['显示名', currentUser.display_name || '—'],
    ['登录方式', currentUser.legacy_token ? '旧版 Token（只读兼容）' : '账号密码'],
    ['上次登录', formatDateTime(currentUser.last_login_at)],
  ];
  for (const [key, value] of rows) {
    const keyElement = document.createElement('div');
    keyElement.className = 'k';
    keyElement.textContent = key;
    const valueElement = document.createElement('div');
    valueElement.className = 'v';
    valueElement.textContent = value;
    container.append(keyElement, valueElement);
  }
  $('accountHint').textContent = currentUser.must_change_password
    ? '当前账号需要修改初始密码后才能正常使用。'
    : '';
}

async function doLogin() {
  const username = $('loginUser').value.trim();
  const password = $('loginPass').value;
  if (!username || !password) {
    loginStatus('请输入用户名和密码。', 'err');
    return;
  }

  const button = $('loginBtn');
  button.disabled = true;
  loginStatus('正在登录...', 'busy');
  try {
    const data = await api.login(username, password);
    $('loginPass').value = '';
    loginStatus('');
    justLoggedIn = true;
    showApp(data.user);
  } catch (error) {
    loginStatus(error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

async function doSetup() {
  const username = $('setupUser').value.trim();
  const password = $('setupPass').value;
  const confirmPassword = $('setupPass2').value;
  if (!username || !password) {
    setupStatus('请输入用户名和密码。', 'err');
    return;
  }
  if (password.length < 8) {
    setupStatus('密码至少 8 位。', 'err');
    return;
  }
  if (password !== confirmPassword) {
    setupStatus('两次输入的密码不一致。', 'err');
    return;
  }

  const payload = { username, password };
  if (!$('setupTokenRow').hidden) {
    payload.admin_token = $('setupToken').value;
  }

  const button = $('setupBtn');
  button.disabled = true;
  setupStatus('正在创建管理员...', 'busy');
  try {
    const data = await api.setup(payload);
    $('setupPass').value = '';
    $('setupPass2').value = '';
    setupStatus('');
    showApp(data.user);
  } catch (error) {
    setupStatus(error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

async function doChangePassword() {
  if (!currentUser || !currentUser.id) {
    appStatus('当前为旧版 Token 登录，不支持修改密码。', 'err');
    return;
  }
  const oldPassword = $('oldPassword').value;
  const newPassword = $('newPassword').value;
  const confirmPassword = $('newPassword2').value;
  if (!oldPassword || !newPassword) {
    appStatus('请输入原密码和新密码。', 'err');
    return;
  }
  if (newPassword.length < 8) {
    appStatus('新密码至少 8 位。', 'err');
    return;
  }
  if (newPassword !== confirmPassword) {
    appStatus('两次输入的新密码不一致。', 'err');
    return;
  }

  const button = $('changePasswordBtn');
  button.disabled = true;
  appStatus('正在修改密码...', 'busy');
  try {
    await api.changePassword({
      old_password: oldPassword,
      new_password: newPassword,
    });
    $('oldPassword').value = '';
    $('newPassword').value = '';
    $('newPassword2').value = '';
    currentUser.must_change_password = false;
    appStatus('密码已修改，其他登录会话已失效。', 'ok');
  } catch (error) {
    appStatus(error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

function ensureSettingsLoaded(statusId) {
  if (current && current.settings) return true;
  panelStatus(statusId, '设置还在加载，请稍候...', 'busy');
  return false;
}

async function savePanel(payload, statusId, button, renderForm) {
  if (!ensureSettingsLoaded(statusId)) return;
  button.disabled = true;
  panelStatus(statusId, '正在保存...', 'busy');
  try {
    const data = await api.updateSettings(payload);
    if (!current) current = {};
    current.settings = data.settings;
    renderForm();
    panelStatus(statusId, '已保存，下一轮对话生效。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus(statusId, error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

async function resetAllSettings(statusId) {
  if (!confirm('恢复全部 AI 设置为 .env 默认值？')) return;
  panelStatus(statusId, '正在恢复默认...', 'busy');
  try {
    const data = await api.updateSettings({ reset: true });
    if (!current) current = {};
    current.settings = data.settings;
    llmForm.render(current);
    voiceForm.render(current);
    promptForm.render(current);
    panelStatus(statusId, '已恢复全部默认设置。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus(statusId, error.message, 'err');
  }
}

/* ---------- Event wiring ---------- */

$('loginBtn').addEventListener('click', doLogin);
$('loginUser').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') doLogin();
});
$('loginPass').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') doLogin();
});

$('setupBtn').addEventListener('click', doSetup);
$('setupPass2').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') doSetup();
});

$('logout').addEventListener('click', async () => {
  try {
    await api.logout();
  } catch (_) {
    /* Even if the session already expired, clear the UI. */
  }
  showLogin('已退出登录。');
});

$('changePasswordBtn').addEventListener('click', doChangePassword);
$('newPassword2').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') doChangePassword();
});

// All internal links (sidebar, session rows) go through the router so the URL
// changes and refresh/back/forward keep working. Modified clicks are left to
// the browser (open in new tab/window).
document.addEventListener('click', (event) => {
  if (event.defaultPrevented || event.button !== 0) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target.closest('a[href^="/admin"]');
  if (!link || (link.target && link.target !== '_self')) return;
  event.preventDefault();
  navigate(link.getAttribute('href'));
});

window.addEventListener('popstate', () => {
  if (currentUser) renderRoute();
});

$('llmSave').addEventListener('click', () => {
  const payload = llmForm.read();
  if (!payload.llm_base_url) {
    panelStatus('llmStatus', '接口地址不能为空。', 'err');
    return;
  }
  if (!payload.llm_model) {
    panelStatus('llmStatus', '模型名称不能为空。', 'err');
    return;
  }
  if (!Number.isFinite(payload.llm_temperature)) {
    panelStatus('llmStatus', '温度必须是数字。', 'err');
    return;
  }
  savePanel(payload, 'llmStatus', $('llmSave'), () => llmForm.render(current));
});

$('voiceSave').addEventListener('click', () => {
  const payload = voiceForm.read();
  if (!payload.nls_region) {
    panelStatus('voiceStatus', '地域不能为空，例如 cn-shanghai。', 'err');
    return;
  }
  savePanel(payload, 'voiceStatus', $('voiceSave'), () =>
    voiceForm.render(current),
  );
});

$('promptSave').addEventListener('click', () => {
  const payload = promptForm.read();
  if (!payload.system_prompt) {
    panelStatus('promptStatus', '系统提示词不能为空。', 'err');
    return;
  }
  if (!payload.default_city) {
    panelStatus('promptStatus', '默认城市不能为空。', 'err');
    return;
  }
  if (!payload.timezone) {
    panelStatus('promptStatus', '时区不能为空，例如 Asia/Shanghai。', 'err');
    return;
  }
  if (
    !Number.isFinite(payload.idle_timeout_s) ||
    !Number.isFinite(payload.max_history) ||
    !Number.isFinite(payload.vad_end_ms) ||
    !Number.isFinite(payload.vad_short_end_ms) ||
    !Number.isFinite(payload.vad_slow_end_ms) ||
    !Number.isFinite(payload.vad_min_speech_ms)
  ) {
    panelStatus('promptStatus', '空闲结束、历史轮数和断句参数必须是数字。', 'err');
    return;
  }
  if (payload.vad_short_end_ms > payload.vad_end_ms) {
    panelStatus('promptStatus', '短词收尾不能大于普通句收尾。', 'err');
    return;
  }
  if (payload.vad_slow_end_ms < payload.vad_end_ms) {
    panelStatus('promptStatus', '未完句保护不能小于普通句收尾。', 'err');
    return;
  }
  savePanel(payload, 'promptStatus', $('promptSave'), () =>
    promptForm.render(current),
  );
});

$('llmReload').addEventListener('click', () => loadSettings('llmStatus'));
$('voiceReload').addEventListener('click', () => loadSettings('voiceStatus'));
$('promptReload').addEventListener('click', () => loadSettings('promptStatus'));

$('llmReset').addEventListener('click', () => resetAllSettings('llmStatus'));
$('voiceReset').addEventListener('click', () => resetAllSettings('voiceStatus'));
$('promptReset').addEventListener('click', () => resetAllSettings('promptStatus'));

$('llmTestBtn').addEventListener('click', async () => {
  if (!ensureSettingsLoaded('llmTestStatus')) return;
  const button = $('llmTestBtn');
  const result = $('llmTestResult');
  button.disabled = true;
  result.hidden = true;
  panelStatus('llmTestStatus', '正在请求大模型...', 'busy');
  try {
    const data = await api.testLlm(llmForm.read());
    result.hidden = false;
    result.textContent = [
      `接口：${data.provider} / ${data.model}`,
      `地址：${data.base_url}`,
      `温度：${data.temperature} · 思考：${data.thinking ? '开启' : '关闭'}`,
      `延迟：${data.latency_ms} ms`,
      `回复：${data.reply}`,
      data.api_key_set ? '' : '提示：当前未配置 LLM_API_KEY',
    ]
      .filter(Boolean)
      .join('\n');
    panelStatus('llmTestStatus', '测试成功。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('llmTestStatus', '测试失败：' + error.message, 'err');
  } finally {
    button.disabled = false;
  }
});

$('preview').addEventListener('click', async () => {
  if (!ensureSettingsLoaded('voiceStatus')) return;
  const button = $('preview');
  button.disabled = true;
  panelStatus('voiceStatus', '正在合成试听音频...', 'busy');
  preview.clearHint();
  try {
    const blob = await api.synthesizePreview(voiceForm.voiceSettings());
    await preview.play(blob, voiceForm.selectedVoiceLabel());
    panelStatus('voiceStatus', '试听合成完成。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('voiceStatus', '试听失败：' + error.message, 'err');
  } finally {
    button.disabled = false;
  }
});

$('presetApplyBtn').addEventListener('click', async () => {
  if (!ensureSettingsLoaded('promptStatus')) return;
  const preset = promptForm.selectedPreset();
  if (!preset) {
    panelStatus('promptStatus', '请先选择一个模板。', 'err');
    return;
  }

  const button = $('presetApplyBtn');
  button.disabled = true;
  panelStatus('promptStatus', '正在应用模板...', 'busy');
  try {
    const data = await api.updateSettings({ system_prompt: preset.prompt });
    if (!current) current = {};
    current.settings = data.settings;
    promptForm.applyPreset(preset);
    panelStatus(
      'promptStatus',
      `模板“${preset.name}”已生效，下一轮对话使用该角色。`,
      'ok',
    );
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('promptStatus', error.message, 'err');
  } finally {
    button.disabled = false;
  }
});

$('presetSaveBtn').addEventListener('click', async () => {
  if (!ensureSettingsLoaded('promptStatus')) return;
  const name = promptForm.presetName.value.trim();
  const promptText = promptForm.promptInput.value.trim();
  if (!name) {
    panelStatus('promptStatus', '请输入模板名称。', 'err');
    return;
  }
  if (!promptText) {
    panelStatus('promptStatus', '系统提示词不能为空。', 'err');
    return;
  }
  const button = $('presetSaveBtn');
  button.disabled = true;
  panelStatus('promptStatus', '正在保存模板...', 'busy');
  try {
    const created = await api.createPreset({ name, prompt: promptText });
    const data = await api.presets();
    promptForm.setPresets(data.presets, created.preset.id);
    promptForm.presetName.value = '';
    panelStatus(
      'promptStatus',
      '模板已保存。点击“保存提示词与工具”后对对话生效。',
      'ok',
    );
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('promptStatus', error.message, 'err');
  } finally {
    button.disabled = false;
  }
});

$('presetDeleteBtn').addEventListener('click', async () => {
  const presetId = promptForm.selectedCustomId();
  if (!presetId) {
    panelStatus('promptStatus', '只能删除自定义模板。', 'err');
    return;
  }
  if (!confirm('删除这个自定义角色模板？')) return;
  const button = $('presetDeleteBtn');
  button.disabled = true;
  panelStatus('promptStatus', '正在删除模板...', 'busy');
  try {
    await api.deletePreset(presetId);
    const data = await api.presets();
    promptForm.setPresets(data.presets);
    panelStatus('promptStatus', '自定义模板已删除。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('promptStatus', error.message, 'err');
  } finally {
    button.disabled = false;
  }
});

$('toolsAllBtn').addEventListener('click', () => promptForm.setAllTools(true));
$('toolsNoneBtn').addEventListener('click', () => promptForm.setAllTools(false));

(async function boot() {
  try {
    const status = await api.status();
    if (!status.initialized) {
      showSetup(status);
      return;
    }
    if (!status.authenticated) {
      showLogin('请输入管理员账号和密码。');
      return;
    }
    try {
      const data = await api.me();
      data.user.legacy_token = Boolean(data.legacy_token);
      showApp(data.user);
    } catch (error) {
      showLogin(
        error.status === 401 ? '登录已过期，请重新登录。' : error.message,
        error.status === 401 ? '' : 'err',
      );
    }
  } catch (error) {
    showLogin('无法连接服务：' + error.message, 'err');
  }
})();

// Refresh presence only. Never reload a device editor with unsaved changes.
let readingPresence = false;
async function refreshPresence() {
  const view = parseLocation().view;
  if (readingPresence || document.hidden || !currentUser ||
      ![DEFAULT_VIEW, 'devices'].includes(view)) return;
  readingPresence = true;
  try {
    const data = await (await api.request('/admin/api/devices/presence')).json();
    if (!currentUser || parseLocation().view !== view) return;
    if (view === 'devices') {
      await devicesView.updatePresence(data);
    } else if ($('onlineTotal')) {
      $('onlineTotal').textContent = data.online + '/' + data.total + ' 在线';
      $('liveTotal').textContent = data.active;
      $('onlineSummary').textContent = '已注册 ' + data.total + ' 台 · 在线 ' +
        data.online + ' 台 · 每 5 秒更新 · ' + $('onlineSummary').textContent.split(' · ').pop();
    }
  } catch (error) {
    if (error.status === 401) handleError(error);
    else if (view === 'devices') $('deviceListHint').textContent = '在线状态更新失败，正在重试';
    else if ($('onlineTotal')) $('onlineTotal').textContent = '更新失败';
  } finally {
    readingPresence = false;
  }
}
setInterval(refreshPresence, 5000);
document.addEventListener('visibilitychange', refreshPresence);
