/** Light/dark theme toggle, persisted in localStorage. */

const STORAGE_KEY = 'bk_admin_theme';

function currentTheme() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const button = document.getElementById('themeToggle');
  if (button) {
    const label = theme === 'dark' ? '切换到浅色主题' : '切换到深色主题';
    button.title = label;
    button.setAttribute('aria-label', label);
    button.setAttribute('aria-pressed', String(theme === 'dark'));
  }
}

/**
 * The inline script in index.html already applied the saved theme before the
 * first paint; this only wires the toggle button and keeps labels in sync.
 */
export function initTheme() {
  applyTheme(currentTheme());
  const button = document.getElementById('themeToggle');
  if (!button) return;

  button.addEventListener('click', () => {
    const next = currentTheme() === 'dark' ? 'light' : 'dark';
    applyTheme(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch (_) {
      /* Private mode or blocked storage: the theme still switches. */
    }
  });
}
