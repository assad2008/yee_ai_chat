import { $, fillKv, setStatus } from '../dom.js';
import { formatDateTime } from '../format.js';

const ROLE_META = {
  user: { label: '用户', avatar: '你', className: 'chat-user' },
  assistant: { label: '小艾', avatar: '艾', className: 'chat-assistant' },
  system: { label: '系统', avatar: '系', className: 'chat-system' },
};

/** One session with the full back-and-forth transcript. */
export class SessionDetailView {
  constructor(api, onError, getTimeZone) {
    this.api = api;
    this.onError = onError;
    this.getTimeZone = getTimeZone;
    this.info = $('sessionDetailInfo');
    this.messages = $('sessionMessages');
    this.title = $('sessionDetailTitle');
    this.sub = $('sessionDetailSub');
    this.statusId = 'sessionDetailStatus';
    this.requestId = 0;
  }

  clear() {
    this.info.replaceChildren();
    this.messages.replaceChildren();
    this.title.textContent = '对话详情';
    this.sub.textContent = '';
    this.setStatus('');
  }

  async load(sessionId) {
    const requestId = ++this.requestId;
    this.info.replaceChildren();
    this.messages.replaceChildren();
    this.title.textContent = `会话 #${sessionId}`;
    this.sub.textContent = '正在读取会话记录...';
    this.setStatus('正在读取对话...', 'busy');

    try {
      const data = await this.api.session(sessionId);
      if (requestId !== this.requestId) return;
      this.render(data);
      this.setStatus('');
    } catch (error) {
      if (requestId !== this.requestId) return;
      this.info.replaceChildren();
      this.messages.replaceChildren();
      this.sub.textContent = `会话 #${sessionId}`;
      if (error.status === 401) {
        this.onError(error);
        return;
      }
      this.setStatus(
        error.status === 404 ? '会话不存在或已被清理。' : error.message,
        'err',
      );
    }
  }

  render(data) {
    const session = data.session || {};
    const tz = this.getTimeZone ? this.getTimeZone() : '';
    this.title.textContent = `会话 #${session.id}`;
    this.sub.textContent = `${session.device_id || '未知设备'} · ${formatDateTime(session.started_at, tz)}`;

    fillKv(this.info, [
      ['会话 ID', String(session.id ?? '—')],
      ['设备 ID', session.device_id || '—'],
      ['固件版本', session.firmware_version || '—'],
      ['当时角色', session.stage_name || session.stage_id || '当时角色未记录'],
      ['开始时间', formatDateTime(session.started_at, tz)],
      ['结束时间', session.ended_at ? formatDateTime(session.ended_at, tz) : '进行中'],
      ['对话轮次', String(session.turns ?? 0)],
      ['消息条数', String(data.message_count ?? 0)],
    ]);

    this.renderMessages(data.messages || [], session, tz);
  }

  renderMessages(messages, session, tz) {
    this.messages.replaceChildren();

    if (!messages.length) {
      const empty = document.createElement('div');
      empty.className = 'empty-state';
      const title = document.createElement('h3');
      title.textContent = session.last_text ? '历史记录仅保存最后一句' : '暂无消息内容';
      const desc = document.createElement('p');
      desc.className = 'hint';
      desc.textContent = session.last_text || '这条会话未保存详细对话文本。';
      empty.append(title, desc);
      this.messages.appendChild(empty);
      return;
    }

    for (const message of messages) {
      const role = message.role || 'unknown';
      const meta = ROLE_META[role] || {
        label: role === 'unknown' ? '未知角色' : role,
        avatar: '?',
        className: 'chat-system',
      };

      const row = document.createElement('article');
      row.className = 'chat-row ' + meta.className;

      const avatar = document.createElement('div');
      avatar.className = 'chat-avatar';
      avatar.textContent = meta.avatar;
      avatar.setAttribute('aria-hidden', 'true');

      const bubble = document.createElement('div');
      bubble.className = 'chat-bubble';

      const head = document.createElement('div');
      head.className = 'chat-meta';
      const who = document.createElement('strong');
      who.textContent = meta.label;
      const when = document.createElement('time');
      when.textContent = formatDateTime(message.created_at, tz);
      head.append(who, when);

      const text = document.createElement('p');
      text.textContent = message.content ?? '';

      bubble.append(head, text);
      row.append(avatar, bubble);
      this.messages.appendChild(row);
    }
  }

  setStatus(text, kind = '') {
    setStatus(text, kind, this.statusId);
  }
}
