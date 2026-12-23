/** Display-only formatting helpers and metadata maps. */

/** Alibaba NLS speech-rate value (-500..500) to a playback multiplier. */
export function rateMultiplier(rate) {
  if (rate >= 0) return 1 / (1 - rate * 0.001);
  return 1 / (1 - rate * 0.002);
}

export function rateHint(rate) {
  if (rate === 0) return '1.00x（正常）';
  return rateMultiplier(rate).toFixed(2) + 'x' + (rate < 0 ? '（更慢）' : '（更快）');
}

export function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days > 0) return `${days} 天 ${hours} 小时`;
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  if (minutes > 0) return `${minutes} 分 ${total % 60} 秒`;
  return `${total} 秒`;
}

export function formatDateTime(value, timeZone) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const options = { hour12: false };
  if (timeZone) options.timeZone = timeZone;
  try {
    return date.toLocaleString('zh-CN', options);
  } catch (_) {
    return date.toLocaleString('zh-CN', { hour12: false });
  }
}

export function formatTime(value, timeZone) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const options = {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  };
  if (timeZone) options.timeZone = timeZone;
  try {
    return date.toLocaleTimeString('zh-CN', options);
  } catch (_) {
    return date.toLocaleTimeString('zh-CN', {
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  }
}

export function formatTodayDate(timeZone) {
  const options = { year: 'numeric', month: '2-digit', day: '2-digit' };
  if (timeZone) options.timeZone = timeZone;
  try {
    return new Intl.DateTimeFormat('zh-CN', options).format(new Date()).replaceAll('/', '-');
  } catch (_) {
    return new Date().toISOString().slice(0, 10);
  }
}

export function roleLabel(role) {
  return (
    {
      superadmin: '超级管理员',
      operator: '运营',
      viewer: '只读',
    }[role] || role || '—'
  );
}

const ACTION_LABELS = {
  login_success: '登录成功',
  login_failed: '登录失败',
  logout: '退出登录',
  password_changed: '修改密码',
  setup: '初始化管理员',
  setup_failed: '初始化失败',
  settings_updated: '修改全局设置',
  settings_reset: '恢复默认设置',
  device_created: '新增设备',
  device_updated: '修改设备',
  device_config_updated: '修改设备配置',
  device_config_reset: '恢复设备继承',
  device_token_regenerated: '重生成设备 Token',
  device_token_revealed: '查看设备 Token',
  device_deleted: '删除设备',
  prompt_preset_rejected: '拒绝修改模板',
  dialogue_preview: '对话隔离预演',
};

export function actionLabel(action) {
  return ACTION_LABELS[action] || action || '—';
}

export const TOOL_META = {
  get_current_datetime: { label: '时间查询', group: 'time' },
  get_lunar_date: { label: '农历查询', group: 'time' },
  get_solar_term: { label: '节气查询', group: 'time' },
  get_holiday: { label: '节假日查询', group: 'time' },
  calculate: { label: '数学计算', group: 'study' },
  math_quiz: { label: '口算练习', group: 'study' },
  get_culture_content: { label: '国学文化', group: 'study' },
  get_weather: { label: '天气查询', group: 'weather' },
  get_air_quality: { label: '空气质量', group: 'weather' },
  get_life_index: { label: '生活指数', group: 'weather' },
  get_weather_warning: { label: '天气预警', group: 'weather' },
  web_search: { label: '联网搜索', group: 'web' },
};

export const TOOL_GROUPS = [
  { id: 'time', title: '时间与日历' },
  { id: 'study', title: '学习与文化' },
  { id: 'weather', title: '天气与环境' },
  { id: 'web', title: '联网查询' },
  { id: 'other', title: '其他工具' },
];

export function toolLabel(name) {
  return (TOOL_META[name] && TOOL_META[name].label) || name;
}

export function toolGroup(name) {
  return (TOOL_META[name] && TOOL_META[name].group) || 'other';
}

export function sortedUnique(list) {
  return [...new Set((list || []).map((x) => String(x || '').trim()).filter(Boolean))].sort();
}

/**
 * Compute minimal sparse override patch for a device.
 *
 * `overrides` is the server's current `device.overrides` object.
 * `changes` maps whitelisted field keys to `{ mode: 'inherit' | 'override', value }`.
 * Unchanged fields are omitted. Disabled tool arrays are compared after sort+dedupe.
 */
export function devicePatch(overrides, changes, allowedKeys) {
  const patch = {};
  for (const [key, edit] of Object.entries(changes || {})) {
    if (!allowedKeys.has(key)) continue;
    const exists = Object.hasOwn(overrides || {}, key);
    if (edit.mode === 'inherit') {
      if (exists) patch[key] = null;
      continue;
    }
    if (edit.mode !== 'override' || edit.value === undefined || edit.value === null) {
      continue;
    }
    const nextValue = key === 'disabled_tools' ? sortedUnique(edit.value) : edit.value;
    const prevValue = exists
      ? key === 'disabled_tools'
        ? sortedUnique(overrides[key])
        : overrides[key]
      : undefined;
    if (!exists || JSON.stringify(prevValue) !== JSON.stringify(nextValue)) {
      patch[key] = nextValue;
    }
  }
  return patch;
}
