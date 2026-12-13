import { $ } from '../dom.js';
import { actionLabel, formatDateTime } from '../format.js';

const PAGE_SIZE = 50;

export class AuditView {
  constructor(api, onError) {
    this.api = api;
    this.onError = onError;
    this.offset = 0;
    this.total = 0;

    $('auditFilterBtn').addEventListener('click', () => this.load(0));
    $('auditResetBtn').addEventListener('click', () => {
      $('auditAction').value = '';
      $('auditUser').value = '';
      this.load(0);
    });
    $('auditPrev').addEventListener('click', () =>
      this.load(Math.max(0, this.offset - PAGE_SIZE)),
    );
    $('auditNext').addEventListener('click', () => {
      if (this.offset + PAGE_SIZE < this.total) {
        this.load(this.offset + PAGE_SIZE);
      }
    });
  }

  async load(offset = 0) {
    try {
      const data = await this.api.audit({
        limit: PAGE_SIZE,
        offset,
        action: $('auditAction').value.trim(),
        username: $('auditUser').value.trim(),
      });
      this.offset = data.offset;
      this.total = data.total;
      this.render(data);
    } catch (error) {
      this.onError(error);
    }
  }

  render(data) {
    const tbody = $('auditRows');
    tbody.innerHTML = '';

    if (!data.entries.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 6;
      cell.className = 'empty';
      cell.textContent = '暂无审计记录';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const entry of data.entries) {
        const row = document.createElement('tr');
        this._cell(row, formatDateTime(entry.at));
        this._cell(row, entry.username || '—');
        this._cell(row, actionLabel(entry.action));
        this._cell(row, entry.target || '—');
        this._cell(row, entry.detail || '—');
        this._cell(row, entry.ip || '—');
        tbody.appendChild(row);
      }
    }

    const shown = data.entries.length;
    $('auditTotal').textContent = `共 ${data.total} 条`;
    $('auditPage').textContent = shown
      ? `${data.offset + 1}–${data.offset + shown}`
      : '0';
    $('auditPrev').disabled = this.offset <= 0;
    $('auditNext').disabled = this.offset + PAGE_SIZE >= this.total;
  }

  _cell(row, value) {
    const cell = document.createElement('td');
    cell.textContent = value === undefined || value === null ? '—' : String(value);
    row.appendChild(cell);
  }
}
