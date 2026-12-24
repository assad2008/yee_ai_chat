import { AdminApi } from './api.js';
import {
  $,
  canWrite,
  fillKv,
  isSuperadmin,
  openConfirmModal,
  setStatus,
  toast,
} from './dom.js';
import { formatDateTime, formatTime, roleLabel } from './format.js';
import { initTheme } from './theme.js';
import { AuditView } from './views/audit.js';
import {
  renderDashboard,
  renderRecentSessions,
  renderRuntimeConfig,
  renderTurnsFeed,
  updateTopStatus,
} from './views/dashboard.js';
import { DeviceView } from './views/devices.js';
import { DialogueView } from './views/dialogue.js';
import { LlmForm } from './views/llm-form.js';
import { PromptForm } from './views/prompt-form.js';
import { ProfilesView } from './views/profiles.js';
import { ContentAdminView } from './views/content-admin.js';
import { SessionDetailView } from './views/session-detail.js';
import { SessionsView } from './views/sessions.js';
import { renderTurnDetail } from './views/turn-detail.js';
import { VoiceForm } from './views/voice-form.js';
import { VoicePreview } from './views/voice-preview.js';

initTheme();

const api = new AdminApi();
const preview = new VoicePreview();
const llmForm = new LlmForm();
const voiceForm = new VoiceForm(() => preview.stop());
const promptForm = new PromptForm();
const profilesView = new ProfilesView(api, handleError, () => currentUser);
const contentAdminView = new ContentAdminView(api, handleError, () => currentUser);
contentAdminView._onChanged = () => loadContentResources();

/** Views served under /admin/<view>. Keep in sync with server ADMIN_PAGE_VIEWS. */
const VIEWS = new Set([
  'overview',
  'devices',
  'llm',
  'voice',
  'prompt',
  'content',
  'sessions',
  'dialogue',
  'audit',
  'account',
]);
const PROMPT_SECTIONS = new Set(['roles', 'tools', 'safety', 'behavior', 'vad']);
const ACCOUNT_SECTIONS = new Set(['account', 'runtime', 'reset']);
const DEFAULT_VIEW = 'overview';

let currentSettings = null;
let lastDashboard = null;
let lastDashboardAt = null;
let currentUser = null;
let justLoggedIn = false;
let currentTz = 'Asia/Shanghai';
let activeRouteKey = '';

let presenceTimer = null;
let presenceFailures = 0;
let dashboardTimer = null;
let turnsTimer = null;
let readingPresence = false;
let readingDashboard = false;
let readingTurns = false;

let capabilities = { turns: false, dialogue_preview: false };
let currentTurns = [];
let pendingTurns = null;
let selectedTurnId = '';
let turnDetailSeq = 0;
let turnDeviceFilter = '';

const BACKOFF_MS = [5000, 10000, 20000, 30000];

const dialogueView = new DialogueView(api, handleError, () => currentUser);

const devicesView = new DeviceView(api, handleError, () => currentUser);
const sessionsView = new SessionsView(
  api,
  handleError,
  (filters) => updateQueryParams(filters),
  () => currentTz,
);
const sessionDetail = new SessionDetailView(
  api,
  handleError,
  () => currentTz,
);
const auditView = new AuditView(
  api,
  handleError,
  (filters) => updateQueryParams(filters),
  () => currentTz,
);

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

function stopTimers() {
  clearTimeout(presenceTimer);
  presenceTimer = null;
  clearInterval(dashboardTimer);
  dashboardTimer = null;
  clearInterval(turnsTimer);
  turnsTimer = null;
  presenceFailures = 0;
}

function handleError(error) {
  if (error && error.name === 'AbortError') return;
  if (error && error.status === 401) {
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
  appStatus((error && error.message) || '操作失败，请稍后重试。', 'err');
}

function showLogin(message = '请输入管理员账号和密码。', kind = '') {
  stopTimers();
  preview.stop();
  devicesView.clearSensitiveMemory();
  sessionDetail.clear();
  currentUser = null;
  currentSettings = null;
  lastDashboard = null;
  currentTurns = [];
  pendingTurns = null;
  selectedTurnId = '';
  turnDeviceFilter = '';
  capabilities = { turns: false, dialogue_preview: false };
  justLoggedIn = false;
  document.body.classList.remove('rail-open');
  $('appView').hidden = true;
  $('setupView').hidden = true;
  $('userBar').hidden = true;
  $('authTopbar').hidden = false;
  $('loginView').hidden = false;
  $('loginPass').value = '';
  $('loginBtn').disabled = false;
  loginStatus(message, kind);
}

function showSetup(status) {
  stopTimers();
  preview.stop();
  devicesView.clearSensitiveMemory();
  currentUser = null;
  $('appView').hidden = true;
  $('loginView').hidden = true;
  $('userBar').hidden = true;
  $('authTopbar').hidden = false;
  $('setupView').hidden = false;
  $('setupTokenRow').hidden = !status.setup_requires_token;
  $('setupBtn').disabled = false;
  setupStatus('请创建第一个管理员账号。');
}

function applyRoleControls() {
  const writer = canWrite(currentUser);
  const superAdmin = isSuperadmin(currentUser);

  $('llmSave').disabled = !writer;
  $('llmTestBtn').disabled = !writer;
  $('voiceSave').disabled = !writer;
  $('preview').disabled = !writer;
  $('behaviorSave').disabled = !writer;
  $('vadSave').disabled = !writer;
  $('toolsSaveBtn').disabled = !writer;
  $('toolsAllBtn').disabled = !writer;
  $('toolsNoneBtn').disabled = !writer;
  $('stageApplyBtn').disabled = !writer;
  $('deviceAddBtn').hidden = !writer;

  const resetInput = $('resetConfirmInput');
  const resetBtn = $('globalResetBtn');
  if (resetInput && resetBtn) {
    resetInput.disabled = !superAdmin;
    resetBtn.disabled = !superAdmin || resetInput.value.trim() !== '恢复默认';
  }
}

function showApp(user) {
  currentUser = user;
  $('loginView').hidden = true;
  $('setupView').hidden = true;
  $('authTopbar').hidden = true;
  $('appView').hidden = false;
  $('userBar').hidden = false;

  const label = user.display_name || user.username || '管理员';
  $('currentUser').textContent = label + ' · ' + roleLabel(user.role);
  $('userAvatar').textContent = (label[0] || 'A').toUpperCase();

  applyRoleControls();

  if (user.must_change_password) {
    navigate('/admin/account', { replace: true });
  } else {
    renderRoute();
  }
  startPolling();
}

/* ---------- Routing ---------- */

function parseLocation() {
  const path = location.pathname.replace(/\/+$/, '') || '/admin';
  const params = new URLSearchParams(location.search);
  const match = path.match(/^\/admin(?:\/([^/]+))?(?:\/([^/]+))?$/);
  if (!match) return { view: DEFAULT_VIEW, section: '', sessionId: null, params, valid: false };

  const [, first, second] = match;
  if (!first) {
    return { view: DEFAULT_VIEW, section: '', sessionId: null, params, valid: true, canonical: true };
  }
  if (first === 'sessions' && second) {
    if (!/^\d+$/.test(second)) {
      return { view: 'sessions', section: '', sessionId: null, params, valid: false };
    }
    return { view: 'session', section: '', sessionId: Number(second), params, valid: true };
  }
  if (second || !VIEWS.has(first)) {
    return { view: DEFAULT_VIEW, section: '', sessionId: null, params, valid: false };
  }

  let section = params.get('section') || '';
  if (first === 'prompt' && !PROMPT_SECTIONS.has(section)) section = 'roles';
  if (first === 'account' && !ACCOUNT_SECTIONS.has(section)) section = 'account';
  return { view: first, section, sessionId: null, params, valid: true };
}

function routeMeta(route) {
  if (route.view === 'overview') {
    return { nav: 'overview', panel: 'panel-overview', group: '工作台', page: '运行总览' };
  }
  if (route.view === 'devices') {
    return { nav: 'devices', panel: 'panel-devices', group: '工作台', page: '设备管理' };
  }
  if (route.view === 'sessions') {
    return { nav: 'sessions', panel: 'panel-sessions', group: '工作台', page: '对话记录' };
  }
  if (route.view === 'session') {
    return { nav: 'sessions', panel: 'panel-session', group: '工作台', page: '对话详情' };
  }
  if (route.view === 'llm') {
    return { nav: 'models', panel: 'panel-models', subpanel: 'llm', group: '智能体', page: '模型与语音 · 大模型' };
  }
  if (route.view === 'voice') {
    return { nav: 'models', panel: 'panel-models', subpanel: 'voice', group: '智能体', page: '模型与语音 · 音色与语音' };
  }
  if (route.view === 'prompt') {
    if (route.section === 'behavior') {
      return { nav: 'models', panel: 'panel-models', subpanel: 'behavior', group: '智能体', page: '模型与语音 · 对话行为' };
    }
    if (route.section === 'vad') {
      return { nav: 'models', panel: 'panel-models', subpanel: 'vad', group: '智能体', page: '模型与语音 · 断句与播放' };
    }
    if (route.section === 'tools') {
      return { nav: 'tools', panel: 'panel-tools', group: '智能体', page: '工具管理' };
    }
    if (route.section === 'safety') {
      return { nav: 'safety', panel: 'panel-safety', group: '智能体', page: '安全策略' };
    }
    return { nav: 'roles', panel: 'panel-roles', group: '智能体', page: '角色模板' };
  }
  if (route.view === 'content') {
    return { nav: 'content', panel: 'panel-content', group: '智能体', page: '内置内容资源' };
  }
  if (route.view === 'audit') {
    return { nav: 'audit', panel: 'panel-audit', group: '运维', page: '审计日志' };
  }
  if (route.view === 'dialogue') {
    return { nav: 'dialogue', panel: 'panel-dialogue', group: '运维', page: '对话调试' };
  }
  if (route.view === 'account') {
    if (route.section === 'runtime') {
      return { nav: 'settings', panel: 'panel-account', syspanel: 'runtime', group: '运维', page: '系统设置 · 运行配置' };
    }
    if (route.section === 'reset') {
      return { nav: 'settings', panel: 'panel-account', syspanel: 'reset', group: '运维', page: '系统设置 · 恢复默认' };
    }
    return { nav: 'settings', panel: 'panel-account', syspanel: 'account', group: '运维', page: '系统设置 · 账号与偏好' };
  }
  return { nav: 'overview', panel: 'panel-overview', group: '工作台', page: '运行总览' };
}

function updateQueryParams(values) {
  const params = new URLSearchParams(location.search);
  for (const [k, v] of Object.entries(values)) {
    if (v === undefined || v === null || v === '' || (k === 'offset' && Number(v) === 0)) {
      params.delete(k);
    } else {
      params.set(k, String(v));
    }
  }
  const qs = params.toString();
  const next = location.pathname + (qs ? '?' + qs : '');
  if (next !== location.pathname + location.search) {
    history.replaceState({ path: next }, '', next);
  }
}

function hasDirtyDraft(routeKey) {
  if (routeKey === 'llm') return llmForm.dirty;
  if (routeKey === 'voice') return voiceForm.dirty;
  if (routeKey === 'prompt:behavior') return promptForm.dirtyBehavior;
  if (routeKey === 'prompt:vad') return promptForm.dirtyVad;
  if (routeKey === 'prompt:tools') return promptForm.dirtyTools;
  return false;
}

async function confirmLeaveIfDirty(targetPath) {
  if (!currentUser) return true;
  if (currentUser.must_change_password) {
    toast('请先修改初始密码。');
    return false;
  }
  if (devicesView.dirty) {
    const ok = await devicesView.closeDrawer(false);
    if (!ok) return false;
  }
  const nextRoute = targetPath.split('?')[0];
  const curRoute = location.pathname;
  if (targetPath !== location.pathname + location.search && hasDirtyDraft(activeRouteKey)) {
    if (nextRoute === curRoute && targetPath.includes('section=')) {
      // switching section
    }
    const ok = await openConfirmModal({
      title: '放弃未保存的修改？',
      message: '当前配置标签有未保存的更改，离开后草稿将丢失。',
      confirmText: '放弃并离开',
      danger: true,
    });
    if (!ok) return false;
    llmForm.dirty = false;
    voiceForm.dirty = false;
    promptForm.dirtyBehavior = false;
    promptForm.dirtyVad = false;
    promptForm.dirtyTools = false;
  }
  return true;
}

async function navigate(path, { replace = false, skipGuard = false } = {}) {
  const target = path || '/admin/overview';
  if (!skipGuard && !(await confirmLeaveIfDirty(target))) return;

  preview.stop();
  document.body.classList.remove('rail-open');
  $('menuBtn').setAttribute('aria-expanded', 'false');

  if (target !== location.pathname + location.search) {
    const method = replace ? 'replaceState' : 'pushState';
    history[method]({ path: target }, '', target);
  }
  renderRoute();
}

async function renderRoute() {
  if (!currentUser) return;
  const route = parseLocation();
  if (!route.valid || route.canonical) {
    navigate('/admin/overview', { replace: true, skipGuard: true });
    return;
  }

  // Enforce must_change_password lock to account view
  if (currentUser.must_change_password && route.view !== 'account') {
    navigate('/admin/account', { replace: true, skipGuard: true });
    return;
  }

  // Close drawer cleanly when leaving devices page
  if (route.view !== 'devices') {
    devicesView.clearSensitiveMemory();
  }

  const meta = routeMeta(route);
  activeRouteKey = route.section ? `${route.view}:${route.section}` : route.view;

  // Sidebar active highlight
  for (const link of document.querySelectorAll('#tabs .tab')) {
    const isActive = link.dataset.nav === meta.nav;
    link.classList.toggle('active', isActive);
    if (isActive) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }

  // Topbar breadcrumbs
  $('crumbGroup').textContent = meta.group;
  $('crumbPage').textContent = meta.page;

  // Show target panel
  for (const panel of document.querySelectorAll('main .panel')) {
    panel.hidden = panel.id !== meta.panel;
  }

  // Model & Voice subtabs
  if (meta.subpanel) {
    for (const key of ['llm', 'voice', 'behavior', 'vad']) {
      $('subpanel-' + key).hidden = key !== meta.subpanel;
    }
    for (const tab of document.querySelectorAll('[data-model-tab]')) {
      const on = tab.dataset.modelTab === meta.subpanel;
      tab.classList.toggle('active', on);
      if (on) tab.setAttribute('aria-selected', 'true');
      else tab.setAttribute('aria-selected', 'false');
    }
  }

  // System settings subtabs
  if (meta.syspanel) {
    for (const key of ['account', 'runtime', 'reset']) {
      $('subpanel-' + key).hidden = key !== meta.syspanel;
    }
    for (const tab of document.querySelectorAll('[data-sys-tab]')) {
      const on = tab.dataset.sysTab === meta.syspanel;
      tab.classList.toggle('active', on);
      if (on) tab.setAttribute('aria-selected', 'true');
      else tab.setAttribute('aria-selected', 'false');
    }
  }

  appStatus('');

  if (route.view === 'overview') {
    await loadDashboard();
  } else if (route.view === 'devices') {
    const openId = Number.parseInt(route.params.get('id') || '', 10) || null;
    await devicesView.load(openId);
  } else if (route.view === 'llm' || route.view === 'voice' || route.view === 'prompt') {
    if (!currentSettings) await loadSettings(settingsStatusId(meta));
    else applyRoleControls();
  } else if (route.view === 'content') {
    await Promise.all([loadContentResources(), contentAdminView.load()]);
  } else if (route.view === 'sessions') {
    await sessionsView.syncFromQuery(route.params);
  } else if (route.view === 'session') {
    await sessionDetail.load(route.sessionId);
  } else if (route.view === 'audit') {
    await auditView.syncFromQuery(route.params);
  } else if (route.view === 'dialogue') {
    if (!lastDashboard) await loadDashboard({ onlyRuntime: true });
    if (!capabilities.dialogue_preview) {
      dialogueView.renderDisabled();
    } else {
      if (!currentSettings) await loadSettings('');
      dialogueView.syncRoles(
        promptForm.stages,
        promptForm.activeStageId || currentSettings?.settings?.stage_id,
      );
      dialogueView.renderIdle();
    }
  } else if (route.view === 'account') {
    renderAccount();
    if (meta.syspanel === 'runtime') await loadDashboard({ onlyRuntime: true });
    applyRoleControls();
  }

  window.scrollTo(0, 0);
}

function settingsStatusId(meta) {
  if (meta.subpanel === 'llm') return 'llmStatus';
  if (meta.subpanel === 'voice') return 'voiceStatus';
  if (meta.subpanel === 'behavior') return 'behaviorStatus';
  if (meta.subpanel === 'vad') return 'vadStatus';
  if (meta.nav === 'tools') return 'toolsStatus';
  if (meta.nav === 'roles') return 'rolesStatus';
  return 'status';
}

/* ---------- Data Loaders ---------- */

async function loadDashboard({ onlyRuntime = false, silent = false } = {}) {
  if (readingDashboard) return;
  readingDashboard = true;
  if (!silent && !onlyRuntime) $('dashStaleNotice').hidden = true;
  try {
    const data = await api.dashboard();
    lastDashboard = data;
    lastDashboardAt = new Date();
    currentTz = data.runtime?.timezone || 'Asia/Shanghai';
    if (data.capabilities) {
      capabilities = { ...capabilities, ...data.capabilities };
      const navDlg = $('navDialogue');
      if (navDlg) navDlg.hidden = !capabilities.dialogue_preview;
    }
    justLoggedIn = false;

    if (onlyRuntime) {
      renderRuntimeConfig(data);
    } else {
      renderDashboard(data, lastDashboardAt);
      $('dashStaleNotice').hidden = true;
      if (capabilities.turns) {
        await loadRecentTurns({ keepSelection: Boolean(selectedTurnId) });
      } else {
        try {
          const recent = await api.sessions({ limit: 7, offset: 0 });
          renderRecentSessions(recent, currentTz);
        } catch (err) {
          if (err.status === 401) throw err;
          const wrap = $('recentSessionsWrap');
          if (wrap) {
            const p = document.createElement('p');
            p.className = 'hint';
            p.textContent = '最近会话读取失败：' + err.message;
            wrap.replaceChildren(p);
          }
        }
      }
    }
  } catch (error) {
    if (error.status === 401) {
      handleError(error);
    } else if (!onlyRuntime && lastDashboard) {
      updateTopStatus(Boolean(lastDashboard.config?.configured), true, '状态更新失败');
      $('dashStaleNotice').hidden = false;
      $('dashStaleText').textContent =
        `状态更新失败（${error.message}），已保留 ${formatTime(lastDashboardAt, currentTz)} 的快照。`;
    } else {
      updateTopStatus(null, true, '读取失败');
      handleError(error);
    }
  } finally {
    readingDashboard = false;
  }
}

function renderAllSettings(data) {
  currentSettings = data;
  const writer = canWrite(currentUser);
  const superAdmin = isSuperadmin(currentUser);
  llmForm.render(data, { canWrite: writer, canEditSecrets: superAdmin });
  voiceForm.render(data, { canWrite: writer, canEditSecrets: superAdmin });
  promptForm.render(data, { canWrite: writer });
  if (data.settings?.timezone) currentTz = data.settings.timezone;
  applyRoleControls();
  void profilesView.load();
}

async function loadContentResources() {
  if (!currentUser || !$('contentResourcesList')) return;
  try {
    const data = await api.contentResources();
    promptForm.renderContentResources(data);
  } catch (error) {
    $('contentResourcesSummary').textContent =
      '内容资源暂不可读取：' + (error?.message || '请求失败');
  }
}

async function loadSettings(statusId = 'llmStatus') {
  if (statusId) panelStatus(statusId, '正在读取设置...', 'busy');
  try {
    const data = await api.fetchSettings();
    renderAllSettings(data);
    if (statusId) panelStatus(statusId, '已加载当前设置。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else if (statusId) panelStatus(statusId, error.message, 'err');
    else handleError(error);
  }
}

function renderAccount() {
  if (!currentUser) return;
  fillKv($('accountInfo'), [
    ['用户名', currentUser.username],
    ['角色', roleLabel(currentUser.role)],
    ['显示名', currentUser.display_name || '—'],
    ['登录方式', currentUser.legacy_token ? '旧版 Token（兼容模式）' : '账号密码'],
    ['上次登录', formatDateTime(currentUser.last_login_at, currentTz)],
  ]);
  $('accountHint').textContent = currentUser.must_change_password
    ? '当前账号需要修改初始密码后才能继续使用其他功能。'
    : '';
  const isLegacy = Boolean(currentUser.legacy_token || !currentUser.id);
  $('changePasswordBtn').disabled = isLegacy;
  $('oldPassword').disabled = isLegacy;
  $('newPassword').disabled = isLegacy;
  $('newPassword2').disabled = isLegacy;
  if (isLegacy) {
    setStatus('旧版 Token 登录不支持修改密码。', '', 'accountStatus');
  }
}

/* ---------- Polling with Backoff ---------- */

function scheduleNextPresence() {
  clearTimeout(presenceTimer);
  const delay = BACKOFF_MS[Math.min(presenceFailures, BACKOFF_MS.length - 1)];
  presenceTimer = setTimeout(pollPresence, delay);
}

async function pollPresence() {
  if (!currentUser || document.hidden) {
    scheduleNextPresence();
    return;
  }
  const view = parseLocation().view;
  if (view !== 'overview' && view !== 'devices') {
    scheduleNextPresence();
    return;
  }
  if (readingPresence) {
    scheduleNextPresence();
    return;
  }
  readingPresence = true;
  try {
    const data = await api.presence();
    presenceFailures = 0;
    if (!currentUser || parseLocation().view !== view) return;
    if (view === 'devices') {
      await devicesView.updatePresence(data);
    } else if (view === 'overview') {
      const onlineEl = $('onlineTotal');
      if (onlineEl) {
        onlineEl.replaceChildren(
          document.createTextNode(String(data.online)),
          (() => {
            const s = document.createElement('small');
            s.textContent = `/ ${data.total}`;
            return s;
          })(),
        );
      }
      const liveEl = $('liveTotal');
      if (liveEl) liveEl.textContent = String(data.active);
      if (lastDashboard) {
        updateTopStatus(Boolean(lastDashboard.config?.configured), false);
      }
    }
  } catch (error) {
    if (error.status === 401) {
      handleError(error);
      return;
    }
    presenceFailures += 1;
    if (view === 'overview') {
      updateTopStatus(null, true, '在线状态更新失败');
    } else if (view === 'devices') {
      $('deviceListHint').textContent = '在线状态更新失败，正在重试...';
    }
  } finally {
    readingPresence = false;
    if (currentUser) scheduleNextPresence();
  }
}

async function loadRecentTurns({ keepSelection = true, background = false } = {}) {
  if (!capabilities.turns || readingTurns) return;
  readingTurns = true;
  try {
    const data = await api.turns({ limit: 7, device_id: turnDeviceFilter });
    const nextTurns = data.turns || [];

    // Update device filter options without resetting current selection.
    const filterEl = $('dashDeviceFilter');
    if (filterEl) {
      const seen = data.devices_seen || [];
      const cur = filterEl.value;
      filterEl.replaceChildren();
      const allOpt = document.createElement('option');
      allOpt.value = '';
      allOpt.textContent = '全部设备';
      filterEl.appendChild(allOpt);
      for (const devId of seen) {
        const opt = document.createElement('option');
        opt.value = devId;
        opt.textContent = devId;
        filterEl.appendChild(opt);
      }
      filterEl.value = cur;
    }

    const allLink = $('dashAllSessionsLink');
    if (allLink) {
      allLink.href = turnDeviceFilter
        ? `/admin/sessions?device_id=${encodeURIComponent(turnDeviceFilter)}`
        : '/admin/sessions';
    }

    const updatedEl = $('dashTurnsUpdated');
    if (updatedEl) updatedEl.textContent = `${formatTime(new Date(), currentTz)} 更新`;

    const newBtn = $('dashNewTurnsBtn');
    if (background && keepSelection && selectedTurnId && currentTurns.length && nextTurns.length) {
      const known = new Set(currentTurns.map((t) => t.turn_id));
      const newCount = nextTurns.filter((t) => !known.has(t.turn_id)).length;
      if (newCount > 0) {
        pendingTurns = nextTurns;
        if (newBtn) {
          newBtn.hidden = false;
          newBtn.textContent = `有 ${newCount} 条新记录，点击查看`;
        }
        return;
      }
    }

    pendingTurns = null;
    if (newBtn) newBtn.hidden = true;
    currentTurns = nextTurns;

    if (!keepSelection || !selectedTurnId || !currentTurns.some((t) => t.turn_id === selectedTurnId)) {
      selectedTurnId = currentTurns[0]?.turn_id || '';
    }
    renderTurnsFeed(currentTurns, {
      selectedTurnId,
      tz: currentTz,
      onSelect: selectTurn,
    });
    if (selectedTurnId) {
      await loadTurnDetail(selectedTurnId);
    } else {
      renderTurnDetail($('dashTurnDetailCard'), null, currentTz);
    }
  } catch (error) {
    if (error.status === 401) handleError(error);
  } finally {
    readingTurns = false;
  }
}

async function selectTurn(turnId) {
  selectedTurnId = turnId;
  renderTurnsFeed(currentTurns, {
    selectedTurnId,
    tz: currentTz,
    onSelect: selectTurn,
  });
  await loadTurnDetail(turnId);
}

async function loadTurnDetail(turnId) {
  const seq = ++turnDetailSeq;
  try {
    const data = await api.turn(turnId);
    if (seq !== turnDetailSeq) return;
    renderTurnDetail($('dashTurnDetailCard'), data.turn, currentTz);
  } catch (error) {
    if (seq !== turnDetailSeq) return;
    if (error.status === 401) handleError(error);
  }
}

function startPolling() {
  stopTimers();
  scheduleNextPresence();
  dashboardTimer = setInterval(() => {
    if (!currentUser || document.hidden) return;
    if (parseLocation().view === 'overview') {
      loadDashboard({ silent: true });
    }
  }, 30000);
  turnsTimer = setInterval(() => {
    if (!currentUser || document.hidden || !capabilities.turns) return;
    if (parseLocation().view === 'overview') {
      loadRecentTurns({ keepSelection: true, background: true });
    }
  }, 10000);
}

/* ---------- Auth Actions ---------- */

async function doLogin() {
  const username = $('loginUser').value.trim();
  const password = $('loginPass').value;
  if (!username || !password) {
    loginStatus('请输入用户名和密码。', 'err');
    return;
  }
  const btn = $('loginBtn');
  btn.disabled = true;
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
    btn.disabled = false;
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
  const btn = $('setupBtn');
  btn.disabled = true;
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
    btn.disabled = false;
  }
}

async function doChangePassword() {
  if (!currentUser || !currentUser.id) {
    setStatus('当前为旧版 Token 登录，不支持修改密码。', 'err', 'accountStatus');
    return;
  }
  const oldPassword = $('oldPassword').value;
  const newPassword = $('newPassword').value;
  const confirmPassword = $('newPassword2').value;
  if (!oldPassword || !newPassword) {
    setStatus('请输入原密码和新密码。', 'err', 'accountStatus');
    return;
  }
  if (newPassword.length < 8) {
    setStatus('新密码至少 8 位。', 'err', 'accountStatus');
    return;
  }
  if (newPassword !== confirmPassword) {
    setStatus('两次输入的新密码不一致。', 'err', 'accountStatus');
    return;
  }
  const btn = $('changePasswordBtn');
  btn.disabled = true;
  setStatus('正在修改密码...', 'busy', 'accountStatus');
  try {
    await api.changePassword({ old_password: oldPassword, new_password: newPassword });
    $('oldPassword').value = '';
    $('newPassword').value = '';
    $('newPassword2').value = '';
    currentUser.must_change_password = false;
    setStatus('密码已修改，其他设备会话已退出。', 'ok', 'accountStatus');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else setStatus(error.message, 'err', 'accountStatus');
  } finally {
    btn.disabled = false;
  }
}

/* ---------- Settings Save Helpers ---------- */

async function savePanel(payload, statusId, button, afterRender) {
  if (!currentSettings) {
    panelStatus(statusId, '设置尚未加载完成，请稍候。', 'busy');
    return false;
  }
  button.disabled = true;
  panelStatus(statusId, '正在保存...', 'busy');
  try {
    const data = await api.updateSettings(payload);
    currentSettings.settings = data.settings;
    if (data.settings?.timezone) currentTz = data.settings.timezone;
    await afterRender(data);
    panelStatus(statusId, '已保存，下一轮对话生效。', 'ok');
    toast('配置已保存。');
    return true;
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus(statusId, error.message, 'err');
    return false;
  } finally {
    applyRoleControls();
  }
}

/* ---------- Event Wiring ---------- */

$('menuBtn').addEventListener('click', () => {
  if (window.matchMedia('(max-width: 1050px)').matches) {
    const open = document.body.classList.toggle('rail-open');
    $('menuBtn').setAttribute('aria-expanded', String(open));
  } else {
    document.body.classList.toggle('rail-fold');
  }
});

$('sidebarVeil').addEventListener('click', () => {
  document.body.classList.remove('rail-open');
  $('menuBtn').setAttribute('aria-expanded', 'false');
});

$('loginBtn').addEventListener('click', doLogin);
$('loginUser').addEventListener('keydown', (e) => { if (e.key === 'Enter') doLogin(); });
$('loginPass').addEventListener('keydown', (e) => { if (e.key === 'Enter') doLogin(); });

$('setupBtn').addEventListener('click', doSetup);
$('setupPass2').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSetup(); });

$('logout').addEventListener('click', async () => {
  try {
    await api.logout();
  } catch (_) {
    /* Even if already expired, clear UI */
  }
  showLogin('已退出登录。');
});

$('changePasswordBtn').addEventListener('click', doChangePassword);
$('newPassword2').addEventListener('keydown', (e) => { if (e.key === 'Enter') doChangePassword(); });

$('dashRefreshBtn').addEventListener('click', () => loadDashboard());
$('dashRetryBtn').addEventListener('click', () => loadDashboard());
$('runtimeRefreshBtn').addEventListener('click', () => loadDashboard({ onlyRuntime: true }));
$('dashDeviceFilter').addEventListener('change', (e) => {
  turnDeviceFilter = e.target.value;
  selectedTurnId = '';
  loadRecentTurns({ keepSelection: false });
});
$('dashNewTurnsBtn').addEventListener('click', async () => {
  if (!pendingTurns) return;
  currentTurns = pendingTurns;
  pendingTurns = null;
  $('dashNewTurnsBtn').hidden = true;
  selectedTurnId = currentTurns[0]?.turn_id || '';
  renderTurnsFeed(currentTurns, {
    selectedTurnId,
    tz: currentTz,
    onSelect: selectTurn,
  });
  if (selectedTurnId) await loadTurnDetail(selectedTurnId);
});

// SPA link delegation for all /admin links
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

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && currentUser) {
    pollPresence();
    if (parseLocation().view === 'overview') loadDashboard({ silent: true });
  }
});

// LLM
$('llmSave').addEventListener('click', () => {
  const payload = llmForm.read({ includeSecret: isSuperadmin(currentUser) });
  if (!/^https?:\/\/.+/.test(payload.llm_base_url)) {
    panelStatus('llmStatus', '接口地址必须是有效的 http(s) URL。', 'err');
    $('llmBaseUrl').focus();
    return;
  }
  if (!payload.llm_model || payload.llm_model.length > 80) {
    panelStatus('llmStatus', '模型名称不能为空且不超过 80 个字符。', 'err');
    $('llmModel').focus();
    return;
  }
  if (!Number.isFinite(payload.llm_temperature) || payload.llm_temperature < 0 || payload.llm_temperature > 2) {
    panelStatus('llmStatus', '温度必须在 0 到 2 之间。', 'err');
    return;
  }
  savePanel(payload, 'llmStatus', $('llmSave'), () => {
    llmForm.render(currentSettings, {
      canWrite: canWrite(currentUser),
      canEditSecrets: isSuperadmin(currentUser),
    });
  });
});

$('llmReload').addEventListener('click', async () => {
  if (llmForm.dirty) {
    const ok = await openConfirmModal({
      title: '重新加载大模型配置？',
      message: '未保存的草稿将被服务端当前配置替换。',
      confirmText: '重新加载',
    });
    if (!ok) return;
  }
  await loadSettings('llmStatus');
});

$('llmTestBtn').addEventListener('click', async () => {
  if (!canWrite(currentUser)) return;
  const button = $('llmTestBtn');
  const result = $('llmTestResult');
  const payload = llmForm.read({ includeSecret: isSuperadmin(currentUser) });
  if (!/^https?:\/\/.+/.test(payload.llm_base_url)) {
    panelStatus('llmTestStatus', '测试失败：接口地址必须是 http(s) URL。', 'err');
    return;
  }
  button.disabled = true;
  result.hidden = true;
  panelStatus('llmTestStatus', '正在请求大模型...', 'busy');
  try {
    const data = await api.testLlm(payload);
    result.hidden = false;
    result.textContent = [
      `提供方 / 模型：${data.provider} / ${data.model}`,
      `延迟：${data.latency_ms} ms`,
      `回复：${data.reply}`,
      data.api_key_set ? '' : '提示：当前未配置 API Key',
    ].filter(Boolean).join('\n');
    panelStatus('llmTestStatus', '测试成功（未保存表单）。', 'ok');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else panelStatus('llmTestStatus', '测试失败：' + error.message, 'err');
  } finally {
    applyRoleControls();
  }
});

// Voice
$('voiceSave').addEventListener('click', () => {
  const payload = voiceForm.read({ includeSecrets: isSuperadmin(currentUser) });
  if (!payload.nls_region) {
    panelStatus('voiceStatus', '地域不能为空，例如 cn-shanghai。', 'err');
    $('nlsRegion').focus();
    return;
  }
  savePanel(payload, 'voiceStatus', $('voiceSave'), () => {
    voiceForm.render(currentSettings, {
      canWrite: canWrite(currentUser),
      canEditSecrets: isSuperadmin(currentUser),
    });
  });
});

$('voiceReload').addEventListener('click', async () => {
  if (voiceForm.dirty) {
    const ok = await openConfirmModal({
      title: '重新加载语音配置？',
      message: '未保存的语音参数草稿将被替换。',
      confirmText: '重新加载',
    });
    if (!ok) return;
  }
  await loadSettings('voiceStatus');
});

$('preview').addEventListener('click', async () => {
  if (!canWrite(currentUser)) return;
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
    applyRoleControls();
  }
});

// Behavior
$('behaviorSave').addEventListener('click', () => {
  const payload = promptForm.readBehavior();
  if (!payload.default_city) {
    panelStatus('behaviorStatus', '默认城市不能为空。', 'err');
    $('defaultCity').focus();
    return;
  }
  if (!payload.timezone) {
    panelStatus('behaviorStatus', '时区不能为空，例如 Asia/Shanghai。', 'err');
    $('timezone').focus();
    return;
  }
  if (!Number.isFinite(payload.idle_timeout_s) || payload.idle_timeout_s < 0 || payload.idle_timeout_s > 600) {
    panelStatus('behaviorStatus', '空闲结束时间需在 0–600 秒之间。', 'err');
    $('idleTimeout').focus();
    return;
  }
  if (!Number.isFinite(payload.max_history) || payload.max_history < 1 || payload.max_history > 50) {
    panelStatus('behaviorStatus', '历史轮数需在 1–50 之间。', 'err');
    $('maxHistory').focus();
    return;
  }
  savePanel(payload, 'behaviorStatus', $('behaviorSave'), (data) => {
    promptForm.renderBehavior(data.settings, canWrite(currentUser));
  });
});

$('behaviorReload').addEventListener('click', async () => {
  if (promptForm.dirtyBehavior) {
    const ok = await openConfirmModal({
      title: '重新加载对话行为？',
      message: '未保存的草稿将被替换。',
      confirmText: '重新加载',
    });
    if (!ok) return;
  }
  await loadSettings('behaviorStatus');
});

// VAD
$('vadSave').addEventListener('click', () => {
  const payload = promptForm.readVad();
  if (
    !Number.isFinite(payload.vad_short_end_ms) ||
    !Number.isFinite(payload.vad_end_ms) ||
    !Number.isFinite(payload.vad_slow_end_ms) ||
    !Number.isFinite(payload.vad_min_speech_ms)
  ) {
    panelStatus('vadStatus', '断句参数必须是数字。', 'err');
    return;
  }
  if (payload.vad_short_end_ms > payload.vad_end_ms) {
    panelStatus('vadStatus', '短词收尾不能大于普通句收尾。', 'err');
    $('vadShortEnd').focus();
    return;
  }
  if (payload.vad_slow_end_ms < payload.vad_end_ms) {
    panelStatus('vadStatus', '未完句保护不能小于普通句收尾。', 'err');
    $('vadSlowEnd').focus();
    return;
  }
  savePanel(payload, 'vadStatus', $('vadSave'), (data) => {
    promptForm.renderVad(data.settings, canWrite(currentUser));
  });
});

$('vadReload').addEventListener('click', async () => {
  if (promptForm.dirtyVad) {
    const ok = await openConfirmModal({
      title: '重新加载断句与播放？',
      message: '未保存的草稿将被替换。',
      confirmText: '重新加载',
    });
    if (!ok) return;
  }
  await loadSettings('vadStatus');
});

// Roles
$('stageApplyBtn').addEventListener('click', async () => {
  if (!canWrite(currentUser) || !currentSettings) return;
  const target = promptForm.selectedStage();
  const active = promptForm.activeStage();
  if (!target || target.id === active?.id) return;

  const ok = await openConfirmModal({
    title: '应用角色模板到全局？',
    message:
      `即将把全局角色从「${active?.name || '—'}」切换为「${target.name}」。` +
      '切换后下一轮对话生效；已单独指定角色的设备不受影响。',
    confirmText: '确认应用',
  });
  if (!ok) return;

  await savePanel(
    { stage_id: target.id },
    'rolesStatus',
    $('stageApplyBtn'),
    (data) => {
      promptForm.activeStageId = data.settings.stage_id;
      promptForm.previewStageId = data.settings.stage_id;
      promptForm.renderRoles();
      promptForm.renderSafety();
    },
  );
});

// Tools
$('toolsAllBtn').addEventListener('click', () => promptForm.setVisibleTools(true));
$('toolsNoneBtn').addEventListener('click', () => promptForm.setVisibleTools(false));
$('toolsReloadBtn').addEventListener('click', async () => {
  if (promptForm.dirtyTools) {
    const ok = await openConfirmModal({
      title: '重新加载工具配置？',
      message: '未保存的工具选择草稿将被替换。',
      confirmText: '重新加载',
    });
    if (!ok) return;
  }
  await loadSettings('toolsStatus');
});

$('toolsSaveBtn').addEventListener('click', async () => {
  if (!canWrite(currentUser) || !currentSettings) return;
  const payload = promptForm.readTools();
  if (promptForm.toolsRegistryReady && promptForm.tools.length > 0) {
    const remaining = promptForm.tools.filter(
      (t) => !payload.disabled_tools.includes(t.name),
    ).length;
    if (payload.tools_enabled && remaining === 0) {
      const ok = await openConfirmModal({
        title: '确认禁用所有工具？',
        message: '已开启工具总开关但所有工具都被禁用，模型将无法调用任何服务端工具。',
        confirmText: '仍然保存',
        danger: true,
      });
      if (!ok) return;
    }
  }
  const ok = await savePanel(
    payload,
    'toolsStatus',
    $('toolsSaveBtn'),
    async () => {
      // Re-fetch full GET /admin/api/settings so registry flags & catalog stay fresh.
      const refreshed = await api.fetchSettings();
      currentSettings = refreshed;
      promptForm.renderTools(refreshed, canWrite(currentUser));
    },
  );
  if (ok) promptForm.dirtyTools = false;
});

// System reset (superadmin only, exclusive entry)
$('resetConfirmInput').addEventListener('input', () => {
  const ready = isSuperadmin(currentUser) && $('resetConfirmInput').value.trim() === '恢复默认';
  $('globalResetBtn').disabled = !ready;
});

$('globalResetBtn').addEventListener('click', async () => {
  if (!isSuperadmin(currentUser)) return;
  if ($('resetConfirmInput').value.trim() !== '恢复默认') return;
  const btn = $('globalResetBtn');
  btn.disabled = true;
  setStatus('正在恢复默认设置...', 'busy', 'resetStatus');
  try {
    await api.updateSettings({ reset: true });
    $('resetConfirmInput').value = '';
    const refreshed = await api.fetchSettings();
    renderAllSettings(refreshed);
    await loadDashboard({ onlyRuntime: true });
    setStatus('已恢复全部全局默认设置，独立设备覆盖保留不变。', 'ok', 'resetStatus');
    toast('已恢复全局默认设置。');
  } catch (error) {
    if (error.status === 401) handleError(error);
    else setStatus(error.message, 'err', 'resetStatus');
  } finally {
    applyRoleControls();
  }
});

/* ---------- Boot ---------- */

(async function boot() {
  try {
    const status = await api.status();
    if (status.version) {
      $('sidebarVersion').textContent = 'v' + status.version;
    }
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
