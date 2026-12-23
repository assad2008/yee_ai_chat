import { $, badge, fillKv } from '../dom.js';
import {
  formatDateTime,
  formatDuration,
  formatTime,
  formatTodayDate,
  roleLabel,
} from '../format.js';

function onlineBarSvg(online, total) {
  if (!total || total <= 0) return null;
  const count = Math.min(total, 16);
  const filled = Math.round((Math.min(online, total) / total) * count);
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('class', 'metric-bar');
  svg.setAttribute('viewBox', '0 0 122 28');
  svg.setAttribute('aria-hidden', 'true');
  const step = 122 / count;
  const width = Math.max(2, step * 0.68);
  for (let i = 0; i < count; i += 1) {
    const rect = document.createElementNS(ns, 'rect');
    rect.setAttribute('x', String(i * step));
    rect.setAttribute('y', '4');
    rect.setAttribute('width', String(width));
    rect.setAttribute('height', '20');
    rect.setAttribute('rx', '2');
    rect.setAttribute('fill', i < filled ? 'var(--pulse)' : 'var(--line)');
    svg.appendChild(rect);
  }
  return svg;
}

function metricCell({ label, value, unit = '', valueId = '', extra = null, sub = '' }) {
  const cell = document.createElement('div');
  cell.className = 'metric';

  const labelEl = document.createElement('div');
  labelEl.className = 'metric-label';
  labelEl.textContent = label;

  const kpi = document.createElement('div');
  kpi.className = 'metric-kpi';

  const num = document.createElement('span');
  if (valueId) num.id = valueId;
  num.textContent = String(value);
  if (unit) {
    const unitEl = document.createElement('small');
    unitEl.textContent = unit;
    num.appendChild(unitEl);
  }
  kpi.appendChild(num);
  if (extra) kpi.appendChild(extra);

  cell.append(labelEl, kpi);
  if (sub) {
    const subEl = document.createElement('div');
    subEl.className = 'metric-sub';
    subEl.textContent = sub;
    cell.appendChild(subEl);
  }
  return cell;
}

export function updateTopStatus(configured, stale = false, message = '') {
  const dot = $('topStatusDot');
  const text = $('topStatusText');
  if (!dot || !text) return;
  if (stale) {
    dot.className = 'dot warn';
    text.textContent = message || '状态更新失败';
  } else if (configured === true) {
    dot.className = 'dot ok';
    text.textContent = '配置就绪';
  } else if (configured === false) {
    dot.className = 'dot warn';
    text.textContent = '待配置';
  } else {
    dot.className = 'dot';
    text.textContent = '正在读取';
  }
}

export function renderRuntimeConfig(data) {
  const deviceStats = data.devices || { total: 0, online: 0 };
  const container = $('dashConfig');
  if (!container) return;
  fillKv(container, [
    ['服务版本', `${data.service.name} v${data.service.version}`],
    ['启动时间', formatDateTime(data.service.started_at, data.runtime?.timezone)],
    ['运行时长', formatDuration(data.service.uptime_s)],
    [
      '运行模式',
      data.service.mock_pipeline
        ? badge('模拟管线（mock）', 'warn')
        : badge('正式语音管线', 'ok'),
    ],
    [
      '语音识别 / 合成',
      data.config.nls_configured ? badge('已配置', 'ok') : badge('未配置', 'err'),
    ],
    [
      '大模型',
      [
        `${data.config.llm_provider} / ${data.config.llm_model} `,
        data.config.llm_configured ? badge('已配置', 'ok') : badge('未配置', 'err'),
      ],
    ],
    ['天气数据', data.config.weather === 'qweather' ? '和风天气' : 'Open-Meteo'],
    [
      '联网搜索',
      data.config.web_search ? badge('已配置', 'ok') : badge('未配置', 'warn'),
    ],
    [
      '工具调用',
      !data.config.tools_enabled
        ? badge('已关闭', 'warn')
        : data.config.tools_available
          ? badge('已启用', 'ok')
          : badge('未注册（需检查启动配置）', 'warn'),
    ],
    [
      '设备接入策略',
      `已注册 ${deviceStats.total} 台 · 在线 ${deviceStats.online} 台 · ` +
        (data.config.device_token_required ? '强制 Token 校验' : '免 Token 兼容'),
    ],
    ['总会话数', String(data.sessions.total)],
    ['当前账号', `${data.admin.current}（${roleLabel(data.admin.role)}）`],
  ]);
}

export function renderDashboard(data, updatedAt = new Date()) {
  const deviceStats = data.devices || { total: 0, online: 0 };
  const runtime = data.runtime || {};
  const tz = runtime.timezone || 'Asia/Shanghai';

  const versionEl = $('sidebarVersion');
  if (versionEl && data.service?.version) {
    versionEl.textContent = 'v' + data.service.version;
  }

  updateTopStatus(Boolean(data.config?.configured), false);

  const sub = $('dashSubtitle');
  if (sub) {
    sub.textContent = `今天（${formatTodayDate(tz)}）· 时区 ${tz} · ${formatTime(updatedAt, tz)} 更新`;
  }

  const grid = $('statGrid');
  if (grid) {
    grid.replaceChildren(
      metricCell({
        label: '在线设备',
        value: String(deviceStats.online),
        unit: `/ ${deviceStats.total}`,
        valueId: 'onlineTotal',
        extra: onlineBarSvg(deviceStats.online, deviceStats.total),
        sub: deviceStats.total === 0 ? '尚未注册设备' : `启用 ${deviceStats.enabled ?? deviceStats.total} 台`,
      }),
      metricCell({
        label: '活跃会话',
        value: String(data.sessions.active),
        valueId: 'liveTotal',
        sub: '当前实时连接会话',
      }),
      metricCell({
        label: '今日会话',
        value: String(data.sessions.today_sessions),
        sub: `累计总会话 ${data.sessions.total}`,
      }),
      metricCell({
        label: '今日轮次',
        value: String(data.sessions.today_turns),
        sub: '今日零点后开始的会话轮次',
      }),
    );
  }

  const disabledTools = runtime.disabled_tools || [];
  fillKv($('dashRuntime'), [
    ['当前角色模板', runtime.stage_name || runtime.stage_id || '—'],
    ['策略版本', runtime.policy_version || '—'],
    ['大模型', `${data.config.llm_provider} / ${runtime.model || '—'}`],
    ['模型思考', runtime.thinking ? '开启' : '关闭'],
    ['默认音色', runtime.voice || '—'],
    ['语速 / TTS 音量', `${runtime.speech_rate ?? 0} / ${runtime.volume ?? 0}`],
    [
      '工具调用',
      !data.config.tools_enabled
        ? badge('总开关已关闭', 'warn')
        : disabledTools.length
          ? `已禁用 ${disabledTools.length} 项`
          : '全部允许',
    ],
    ['历史轮数', String(runtime.max_history ?? '—')],
    ['空闲结束', runtime.idle_timeout_s ? `${runtime.idle_timeout_s} 秒` : '不自动结束'],
    ['默认城市 / 时区', `${runtime.default_city || '—'} / ${tz}`],
  ]);

  renderRuntimeConfig(data);

  const foot = $('dashFootMeta');
  if (foot) {
    foot.textContent =
      `AgentServer v${data.service.version} · 运行时长 ${formatDuration(data.service.uptime_s)} · ` +
      `统计窗口：${tz} 今日零点起`;
  }
}

export function renderRecentSessions(data, tz) {
  const wrap = $('recentSessionsWrap');
  if (!wrap) return;
  wrap.replaceChildren();

  const list = (data && data.sessions) || [];
  if (!list.length) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const title = document.createElement('h3');
    title.textContent = '暂无会话记录';
    const desc = document.createElement('p');
    desc.className = 'hint';
    desc.textContent = '设备接入并开始对话后，最近的会话会显示在这里。';
    empty.append(title, desc);
    wrap.appendChild(empty);
    return;
  }

  const tableWrap = document.createElement('div');
  tableWrap.className = 'table-wrap';
  const table = document.createElement('table');
  table.className = 'data-table mobile-cards';

  const thead = document.createElement('thead');
  const hr = document.createElement('tr');
  for (const label of ['开始时间', '设备 ID', '轮次', '最后一句', '']) {
    const th = document.createElement('th');
    th.textContent = label;
    hr.appendChild(th);
  }
  thead.appendChild(hr);

  const tbody = document.createElement('tbody');
  for (const session of list) {
    const tr = document.createElement('tr');
    tr.className = 'clickable';
    tr.dataset.href = '/admin/sessions/' + encodeURIComponent(session.id);

    const timeTd = document.createElement('td');
    timeTd.dataset.label = '开始时间';
    timeTd.textContent = formatTime(session.started_at, tz);

    const devTd = document.createElement('td');
    devTd.className = 'cell-primary';
    devTd.dataset.label = '设备 ID';
    const devStrong = document.createElement('strong');
    devStrong.className = 'mono';
    devStrong.textContent = session.device_id || '未知设备';
    devTd.appendChild(devStrong);

    const turnTd = document.createElement('td');
    turnTd.dataset.label = '轮次';
    turnTd.textContent = String(session.turns ?? 0);

    const textTd = document.createElement('td');
    textTd.dataset.label = '最后一句';
    const ell = document.createElement('span');
    ell.className = 'ell';
    ell.textContent = session.last_text || '—';
    textTd.appendChild(ell);

    const actTd = document.createElement('td');
    actTd.dataset.label = '详情';
    const link = document.createElement('a');
    link.className = 'table-link';
    link.href = '/admin/sessions/' + encodeURIComponent(session.id);
    link.textContent = '详情';
    actTd.appendChild(link);

    tr.append(timeTd, devTd, turnTd, textTd, actTd);
    tr.addEventListener('click', (event) => {
      if (event.target.closest('a')) return;
      link.click();
    });
    tbody.appendChild(tr);
  }

  table.append(thead, tbody);
  tableWrap.appendChild(table);
  wrap.appendChild(tableWrap);
}
