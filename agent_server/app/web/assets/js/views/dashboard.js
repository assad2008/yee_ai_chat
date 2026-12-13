import { $ } from '../dom.js';
import { formatDateTime, formatDuration, roleLabel } from '../format.js';

function statCard(label, value) {
  const card = document.createElement('div');
  card.className = 'stat-card';

  const labelElement = document.createElement('div');
  labelElement.className = 'label';
  labelElement.textContent = label;

  const valueElement = document.createElement('div');
  valueElement.className = 'value';
  valueElement.textContent = value;
  if (label === '设备') valueElement.id = 'onlineTotal';
  if (label === '活跃会话') valueElement.id = 'liveTotal';

  card.append(labelElement, valueElement);
  return card;
}

function badge(text, kind) {
  const element = document.createElement('span');
  element.className = 'badge ' + kind;
  element.textContent = text;
  return element;
}

function fillKv(container, rows) {
  container.innerHTML = '';
  for (const [key, value] of rows) {
    const keyElement = document.createElement('div');
    keyElement.className = 'k';
    keyElement.textContent = key;

    const valueElement = document.createElement('div');
    valueElement.className = 'v';
    if (Array.isArray(value)) {
      for (const part of value) {
        if (part instanceof Node) {
          valueElement.appendChild(part);
        } else if (part !== undefined && part !== null) {
          valueElement.appendChild(document.createTextNode(String(part)));
        }
      }
    } else if (value instanceof Node) {
      valueElement.appendChild(value);
    } else {
      valueElement.textContent = value === undefined || value === null ? '—' : String(value);
    }

    if (key === '设备接入') valueElement.id = 'onlineSummary';
    container.append(keyElement, valueElement);
  }
}

export function renderDashboard(data) {
  const grid = $('statGrid');
  grid.innerHTML = '';
  const deviceStats = data.devices || { total: 0, online: 0 };
  grid.append(
    statCard('服务状态', data.config.configured ? '正常' : '待配置'),
    statCard('运行时长', formatDuration(data.service.uptime_s)),
    statCard('设备', `${deviceStats.online}/${deviceStats.total} 在线`),
    statCard('活跃会话', String(data.sessions.active)),
    statCard('今日会话', String(data.sessions.today_sessions)),
    statCard('今日轮次', String(data.sessions.today_turns)),
    statCard('总会话', String(data.sessions.total)),
  );

  fillKv($('dashConfig'), [
    ['服务版本', `${data.service.name} · v${data.service.version}`],
    ['启动时间', formatDateTime(data.service.started_at)],
    [
      '语音识别 / 合成',
      data.config.nls_configured
        ? badge('已配置', 'ok')
        : badge('未配置', 'err'),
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
      data.config.web_search ? badge('已开启', 'ok') : badge('未配置', 'warn'),
    ],
    [
      '工具调用',
      !data.config.tools_enabled
        ? badge('已关闭', 'warn')
        : data.config.tools_available
          ? badge('已启用', 'ok')
          : badge('已开启（需重启）', 'warn'),
    ],
    [
      '设备接入',
      `已注册 ${deviceStats.total} 台 · 在线 ${deviceStats.online} 台 · ` +
        (data.config.device_token_required ? '需要 Token' : '免 Token'),
    ],
    ['当前账号', `${data.admin.current}（${roleLabel(data.admin.role)}）`],
  ]);

  const runtime = data.runtime;
  const disabledTools = runtime.disabled_tools || [];
  fillKv($('dashRuntime'), [
    ['默认音色', runtime.voice],
    ['语速', String(runtime.speech_rate)],
    ['TTS 合成音量', String(runtime.volume)],
    ['NLS 地域', runtime.nls_region || '—'],
    ['大模型地址', runtime.llm_base_url || '—'],
    ['温度', String(runtime.llm_temperature ?? '—')],
    ['模型思考', runtime.thinking ? '开启' : '关闭'],
    ['禁用工具', disabledTools.length ? disabledTools.join('、') : '无'],
    ['欢迎语', runtime.greeting_text || '（不播放）'],
    ['空闲结束', runtime.idle_timeout_s ? `${runtime.idle_timeout_s} 秒` : '不自动结束'],
    ['历史轮数', String(runtime.max_history)],
    ['默认城市', runtime.default_city],
    ['时区', runtime.timezone],
  ]);
}
