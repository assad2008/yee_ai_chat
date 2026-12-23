import { $, setStatus } from '../dom.js';
import { formatDateTime } from '../format.js';

const PAGE_SIZE = 15;

export class SessionsView {
  constructor(api, onError, onFilterChange, getTimeZone) {
    this.api = api;
    this.onError = onError;
    this.onFilterChange = onFilterChange;
    this.getTimeZone = getTimeZone;
    this.offset = 0;
    this.total = 0;
    this.requestSeq = 0;

    $('sessionFilterBtn').addEventListener('click', () => this.applyFilters(0));
    $('sessionResetBtn').addEventListener('click', () => {
      $('sessionDevice').value = '';
      $('sessionSince').value = '';
      $('sessionUntil').value = '';
      setStatus('', '', 'sessionFilterStatus');
      this.applyFilters(0);
    });
    $('sessionPrev').addEventListener('click', () =>
      this.applyFilters(Math.max(0, this.offset - PAGE_SIZE)),
    );
    $('sessionNext').addEventListener('click', () => {
      if (this.offset + PAGE_SIZE < this.total) {
        this.applyFilters(this.offset + PAGE_SIZE);
      }
    });
  }

  syncFromQuery(params) {
    $('sessionDevice').value = params.get('device_id') || '';
    $('sessionSince').value = params.get('since') || '';
    $('sessionUntil').value = params.get('until') || '';
    const offset = Math.max(0, Number.parseInt(params.get('offset') || '0', 10) || 0);
    return this.load(offset);
  }

  _currentFilters(offset) {
    return {
      device_id: $('sessionDevice').value.trim(),
      since: $('sessionSince').value,
      until: $('sessionUntil').value,
      offset,
    };
  }

  applyFilters(offset = 0) {
    const since = $('sessionSince').value;
    const until = $('sessionUntil').value;
    if (since && until && since > until) {
      setStatus('开始日期不能晚于结束日期。', 'err', 'sessionFilterStatus');
      return;
    }
    setStatus('', '', 'sessionFilterStatus');
    const filters = this._currentFilters(offset);
    if (this.onFilterChange) this.onFilterChange(filters);
    this.load(offset);
  }

  async load(offset = 0) {
    const tz = this.getTimeZone ? this.getTimeZone() : '';
    const tzTag = $('sessionTzTag');
    if (tzTag) tzTag.textContent = tz ? `时区 ${tz}` : '按会话分组';

    const seq = ++this.requestSeq;
    try {
      const data = await this.api.sessions({
        limit: PAGE_SIZE,
        offset,
        device_id: $('sessionDevice').value.trim(),
        since: $('sessionSince').value,
        until: $('sessionUntil').value,
      });
      if (seq !== this.requestSeq) return;
      this.offset = data.offset;
      this.total = data.total;
      this.render(data, tz);
    } catch (error) {
      if (seq !== this.requestSeq) return;
      this.onError(error);
    }
  }

  render(data, tz) {
    const tbody = $('sessionRows');
    tbody.replaceChildren();

    if (!data.sessions.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 8;
      cell.className = 'empty';
      cell.textContent = '暂无匹配的会话记录。';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const session of data.sessions) {
        const tr = document.createElement('tr');
        tr.className = 'clickable';

        this._cell(tr, '#' + session.id, '会话', 'mono');
        this._cell(tr, session.device_id || '未知设备', '设备 ID', 'mono cell-primary');
        this._cell(tr, session.firmware_version || '—', '固件版本');
        this._cell(tr, formatDateTime(session.started_at, tz), '开始时间');
        this._cell(
          tr,
          session.ended_at ? formatDateTime(session.ended_at, tz) : '进行中',
          '结束时间',
        );
        this._cell(tr, session.turns ?? 0, '轮次');

        const lastTd = document.createElement('td');
        lastTd.dataset.label = '最后一句';
        const ell = document.createElement('span');
        ell.className = 'ell';
        ell.textContent = session.last_text || '—';
        lastTd.appendChild(ell);
        tr.appendChild(lastTd);

        const actTd = document.createElement('td');
        actTd.dataset.label = '对话';
        const link = document.createElement('a');
        link.className = 'table-link';
        link.href = '/admin/sessions/' + encodeURIComponent(session.id);
        const count = Number(session.message_count || 0);
        link.textContent = count ? `查看 ${count} 条` : '查看';
        actTd.appendChild(link);
        tr.appendChild(actTd);

        tr.addEventListener('click', (event) => {
          if (event.target.closest('a')) return;
          link.click();
        });
        tbody.appendChild(tr);
      }
    }

    const shown = data.sessions.length;
    $('sessionTotal').textContent = `共 ${data.total} 条会话`;
    $('sessionPage').textContent = shown
      ? `${data.offset + 1}–${data.offset + shown}`
      : '0';
    $('sessionPrev').disabled = this.offset <= 0;
    $('sessionNext').disabled = this.offset + PAGE_SIZE >= this.total;
  }

  _cell(row, value, label, cls = '') {
    const td = document.createElement('td');
    td.dataset.label = label;
    if (cls) td.className = cls;
    td.textContent = value === undefined || value === null ? '—' : String(value);
    row.appendChild(td);
  }
}
