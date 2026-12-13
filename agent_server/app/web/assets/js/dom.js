/** Small DOM helpers shared by the views. */

export const $ = (id) => document.getElementById(id);

export function setStatus(text, kind = '', id = 'status') {
  const element = $(id);
  if (!element) return;
  element.textContent = text;
  element.className = 'status' + (kind ? ' ' + kind : '');
}
