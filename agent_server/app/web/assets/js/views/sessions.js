import { $ } from '../dom.js';
import { formatDateTime } from '../format.js';

const PAGE_SIZE = 25;

export class SessionsView {
  constructor(api, onError) {
    this.api = api;
    this.onError = onError;
    this.offset = 0;
    this.total = 0;

    $('sessionFilterBtn').addEventListener('click', () => this.load(0));
    $('sessionResetBtn').addEventListener('click', () => {
      $('sessionDevice').value = '';
      $('sessionSince').value = '';
      $('sessionUntil').value = '';
      this.load(0);
    });
    $('sessionPrev').addEventListener('click', () =>
      this.load(Math.max(0, this.offset - PAGE_SIZE)),
    );
    $('sessionNext').addEventListener('click', () => {
      if (this.offset + PAGE_SIZE < this.total) {
        this.load(this.offset + PAGE_SIZE);
      }
    });
  }

  async load(offset = 0) {
    try {
      const data = await this.api.sessions({
        limit: PAGE_SIZE,
        offset,
        device_id: $('sessionDevice').value.trim(),
        since: $('sessionSince').value,
        until: $('sessionUntil').value,
      });
      this.offset = data.offset;
      this.total = data.total;
      this.render(data);
    } catch (error) {
      this.onError(error);
    }
  }

  render(data) {
    const tbody = $('sessionRows');
    tbody.innerHTML = '';

    if (!data.sessions.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 8;
      cell.className = 'empty';
      cell.textContent = '暂无会话记录';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const session of data.sessions) {
        const row = document.createElement('tr');
        this._cell(row, session.id);
        this._cell(row, session.device_id);
        this._cell(row, session.firmware_version || '—');
        this._cell(row, formatDateTime(session.started_at));
        this._cell(row, session.ended_at ? formatDateTime(session.ended_at) : '进行中');
        this._cell(row, session.turns);
        this._cell(row, session.last_text || '—');

        const cell = document.createElement('td');
        const link = document.createElement('a');
        link.className = 'table-link';
        link.href = '/admin/sessions/' + encodeURIComponent(session.id);
        const count = Number(session.message_count || 0);
        link.textContent = count ? `查看 ${count} 条` : '查看';
        cell.appendChild(link);
        row.appendChild(cell);
        tbody.appendChild(row);
      }
    }

    const shown = data.sessions.length;
    $('sessionTotal').textContent = `共 ${data.total} 条`;
    $('sessionPage').textContent = shown
      ? `${data.offset + 1}–${data.offset + shown}`
      : '0';
    $('sessionPrev').disabled = this.offset <= 0;
    $('sessionNext').disabled = this.offset + PAGE_SIZE >= this.total;
  }

  _cell(row, value) {
    const cell = document.createElement('td');
    cell.textContent = value === undefined || value === null ? '—' : String(value);
    row.appendChild(cell);
  }
}
