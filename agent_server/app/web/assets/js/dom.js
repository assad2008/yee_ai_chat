/** Small DOM helpers shared by the views. */

export const $ = (id) => document.getElementById(id);

export function setStatus(text, kind = '', id = 'status') {
  const element = $(id);
  if (!element) return;
  element.textContent = text;
  element.className = 'status' + (kind ? ' ' + kind : '');
}

let _toastTimer = null;
export function toast(message, duration = 3000) {
  const node = $('toast');
  if (!node) return;
  clearTimeout(_toastTimer);
  node.textContent = message;
  if (duration > 0) {
    _toastTimer = setTimeout(() => {
      node.textContent = '';
    }, duration);
  }
}

export function badge(text, kind = 'neutral') {
  const element = document.createElement('span');
  element.className = 'badge ' + kind;
  element.textContent = text;
  return element;
}

export function statusDot(text, kind = '') {
  const wrap = document.createElement('span');
  wrap.className = 'state-dot';
  const dot = document.createElement('span');
  dot.className = 'dot' + (kind ? ' ' + kind : '');
  wrap.append(dot, document.createTextNode(text));
  return wrap;
}

export function fillKv(container, rows) {
  if (!container) return;
  container.replaceChildren();
  for (const [key, value] of rows) {
    const k = document.createElement('div');
    k.className = 'k';
    k.textContent = key;

    const v = document.createElement('div');
    v.className = 'v';
    if (Array.isArray(value)) {
      for (const part of value) {
        if (part instanceof Node) v.appendChild(part);
        else if (part !== undefined && part !== null) {
          v.appendChild(document.createTextNode(String(part)));
        }
      }
    } else if (value instanceof Node) {
      v.appendChild(value);
    } else {
      v.textContent = value === undefined || value === null || value === ''
        ? '—'
        : String(value);
    }
    container.append(k, v);
  }
}

/**
 * Open a safe modal dialog with optional text confirmation input.
 * Resolves to true when confirmed, false when cancelled.
 */
export function openConfirmModal({
  title,
  message,
  confirmText = '确认',
  cancelText = '取消',
  danger = false,
  requireInput = '',
  inputLabel = '',
}) {
  return new Promise((resolve) => {
    const dialog = $('modalDialog');
    if (!dialog) {
      resolve(window.confirm(message));
      return;
    }

    const previousFocus = document.activeElement;
    dialog.replaceChildren();

    const head = document.createElement('div');
    head.className = 'dialog-head';
    const heading = document.createElement('h2');
    heading.id = 'modalTitle';
    heading.textContent = title || '确认操作';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-btn';
    closeBtn.setAttribute('aria-label', '关闭');
    closeBtn.textContent = '×';
    closeBtn.style.fontSize = '22px';
    head.append(heading, closeBtn);

    const body = document.createElement('div');
    body.className = 'stack dense';
    const msg = document.createElement('p');
    msg.className = 'card-desc';
    msg.style.marginTop = '0';
    msg.textContent = message;
    body.appendChild(msg);

    let confirmInput = null;
    if (requireInput) {
      const field = document.createElement('div');
      field.className = 'field';
      const label = document.createElement('label');
      label.setAttribute('for', 'modalConfirmInput');
      label.textContent = inputLabel || `请输入「${requireInput}」以确认`;
      confirmInput = document.createElement('input');
      confirmInput.id = 'modalConfirmInput';
      confirmInput.placeholder = requireInput;
      confirmInput.autocomplete = 'off';
      field.append(label, confirmInput);
      body.appendChild(field);
    }

    const actions = document.createElement('div');
    actions.className = 'actions';
    actions.style.justifyContent = 'flex-end';
    actions.style.marginTop = '8px';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'ghost';
    cancelBtn.textContent = cancelText;

    const okBtn = document.createElement('button');
    okBtn.type = 'button';
    if (danger) okBtn.className = 'danger-solid';
    okBtn.textContent = confirmText;
    if (requireInput) okBtn.disabled = true;

    if (confirmInput) {
      confirmInput.addEventListener('input', () => {
        okBtn.disabled = confirmInput.value.trim() !== requireInput;
      });
    }

    actions.append(cancelBtn, okBtn);
    body.appendChild(actions);
    dialog.append(head, body);

    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (dialog.open) dialog.close();
      dialog.replaceChildren();
      if (previousFocus && typeof previousFocus.focus === 'function') {
        previousFocus.focus();
      }
      resolve(result);
    };

    closeBtn.addEventListener('click', () => finish(false));
    cancelBtn.addEventListener('click', () => finish(false));
    okBtn.addEventListener('click', () => {
      if (requireInput && confirmInput.value.trim() !== requireInput) return;
      finish(true);
    });
    dialog.addEventListener(
      'cancel',
      (event) => {
        event.preventDefault();
        finish(false);
      },
      { once: true },
    );

    dialog.showModal();
    if (confirmInput) confirmInput.focus();
    else okBtn.focus();
  });
}

export function canWrite(user) {
  return Boolean(user && (user.role === 'superadmin' || user.role === 'operator'));
}

export function isSuperadmin(user) {
  return Boolean(user && user.role === 'superadmin');
}
