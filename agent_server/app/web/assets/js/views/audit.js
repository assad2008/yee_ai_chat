import { $ } from '../dom.js';
import { actionLabel, formatDateTime } from '../format.js';

const PAGE_SIZE = 50;

export class AuditView {
  constructor(api, onError, onFilterChange, getTimeZone) {
    this.api = api;
    this.onError = onError;
    this.onFilterChange = onFilterChange;
    this.getTimeZone = getTimeZone;
    this.offset = 0;
    this.total = 0;
    this.requestSeq = 0;

    $('auditFilterBtn').addEventListener('click', () => this.applyFilters(0));
    $('auditResetBtn').addEventListener('click', () => {
      $('auditAction').value = '';
      $('auditUser').value = '';
      this.applyFilters(0);
    });
    $('auditPrev').addEventListener('click', () =>
      this.applyFilters(Math.max(0, this.offset - PAGE_SIZE)),
    );
    $('auditNext').addEventListener('click', () => {
      if (this.offset + PAGE_SIZE < this.total) {
        this.applyFilters(this.offset + PAGE_SIZE);
      }
    });
  }

  syncFromQuery(params) {
    $('auditAction').value = params.get('action') || '';
    $('auditUser').value = params.get('username') || '';
    const offset = Math.max(0, Number.parseInt(params.get('offset') || '0', 10) || 0);
    return this.load(offset);
  }

  applyFilters(offset = 0) {
    const filters = {
      action: $('auditAction').value.trim(),
      username: $('auditUser').value.trim(),
      offset,
    };
    if (this.onFilterChange) this.onFilterChange(filters);
    this.load(offset);
  }

  async load(offset = 0) {
    const seq = ++this.requestSeq;
    try {
      const data = await this.api.audit({
        limit: PAGE_SIZE,
        offset,
        action: $('auditAction').value.trim(),
        username: $('auditUser').value.trim(),
      });
      if (seq !== this.requestSeq) return;
      this.offset = data.offset;
      this.total = data.total;
      this.render(data);
    } catch (error) {
      if (seq !== this.requestSeq) return;
      this.onError(error);
    }
  }

  render(data) {
    const tbody = $('auditRows');
    tbody.replaceChildren();
    const tz = this.getTimeZone ? this.getTimeZone() : '';

    if (!data.entries.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 6;
      cell.className = 'empty';
      cell.textContent = '暂无匹配的审计记录。';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const entry of data.entries) {
        const tr = document.createElement('tr');

        this._cell(tr, formatDateTime(entry.at, tz), '时间');

        const actionTd = document.createElement('td');
        actionTd.dataset.label = '动作';
        actionTd.className = 'cell-primary';
        const strong = document.createElement('strong');
        strong.textContent = actionLabel(entry.action);
        const code = document.createElement('small');
        code.className = 'mono';
        code.textContent = entry.action || '—';
        actionTd.append(strong, code);
        tr.appendChild(actionTd);

        this._cell(tr, entry.username || '—', '用户');
        this._cell(tr, entry.target || '—', '目标', 'mono');
        this._cell(tr, entry.ip || '—', '来源 IP', 'mono');

        const detailTd = document.createElement('td');
        detailTd.dataset.label = '摘要';
        const text = String(entry.detail || '');
        if (!text) {
          detailTd.textContent = '—';
        } else if (text.length > 36) {
          const details = document.createElement('details');
          details.className = 'audit-detail';
          const sum = document.createElement('summary');
          sum.textContent = text.slice(0, 32) + '…';
          const p = document.createElement('p');
          p.textContent = text;
          details.append(sum, p);
          detailTd.appendChild(details);
        } else {
          detailTd.textContent = text;
        }
        tr.appendChild(detailTd);

        tbody.appendChild(tr);
      }
    }

    const shown = data.entries.length;
    $('auditTotal').textContent = `共 ${data.total} 条审计记录`;
    $('auditPage').textContent = shown
      ? `${data.offset + 1}–${data.offset + shown}`
      : '0';
    $('auditPrev').disabled = this.offset <= 0;
    $('auditNext').disabled = this.offset + PAGE_SIZE >= this.total;
  }

  _cell(row, value, label, cls = '') {
    const td = document.createElement('td');
    td.dataset.label = label;
    if (cls) td.className = cls;
    td.textContent = value === undefined || value === null ? '—' : String(value);
    row.appendChild(td);
  }
}
