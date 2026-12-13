/** Display-only formatting helpers. */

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

export function formatDateTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString('zh-CN', { hour12: false });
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
  settings_updated: '修改设置',
  settings_reset: '恢复默认设置',
  device_created: '新增设备',
  device_updated: '修改设备',
  device_config_updated: '修改设备配置',
  device_config_reset: '恢复设备默认',
  device_token_regenerated: '重生成设备 Token',
  device_deleted: '删除设备',
};

export function actionLabel(action) {
  return ACTION_LABELS[action] || action || '—';
}
