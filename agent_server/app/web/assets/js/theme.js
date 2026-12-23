/** Light/dark theme toggle, persisted in localStorage under bk_admin_theme. */

const STORAGE_KEY = 'bk_admin_theme';

export function currentTheme() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}

export function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const label = theme === 'dark' ? '切换到浅色主题' : '切换到深色主题';
  for (const id of ['themeToggle', 'authThemeToggle']) {
    const button = document.getElementById(id);
    if (button) {
      button.title = label;
      button.setAttribute('aria-label', label);
      button.setAttribute('aria-pressed', String(theme === 'dark'));
    }
  }
  const accountBtn = document.getElementById('accountThemeBtn');
  if (accountBtn) {
    accountBtn.textContent = theme === 'dark' ? '切换为浅色主题' : '切换为深色主题';
  }
}

export function toggleTheme() {
  const next = currentTheme() === 'dark' ? 'light' : 'dark';
  applyTheme(next);
  try {
    localStorage.setItem(STORAGE_KEY, next);
  } catch (_) {
    /* Private mode or blocked storage: the theme still switches. */
  }
}

/**
 * The inline script in index.html already applied the saved theme before the
 * first paint; this wires every toggle button and keeps labels in sync.
 */
export function initTheme() {
  applyTheme(currentTheme());
  for (const id of ['themeToggle', 'authThemeToggle', 'accountThemeBtn']) {
    const button = document.getElementById(id);
    if (button) button.addEventListener('click', toggleTheme);
  }
}
