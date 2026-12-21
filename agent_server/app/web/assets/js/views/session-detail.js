import { $, setStatus } from '../dom.js';
import { formatDateTime } from '../format.js';

const ROLE_META = {
  user: { label: '用户', avatar: '你', className: 'chat-user' },
  assistant: { label: '小艾', avatar: '艾', className: 'chat-assistant' },
};

/** One session with the full back-and-forth transcript. */
export class SessionDetailView {
  constructor(api, onError) {
    this.api = api;
    this.onError = onError;
    this.info = $('sessionDetailInfo');
    this.messages = $('sessionMessages');
    this.sub = $('sessionDetailSub');
    this.statusId = 'sessionDetailStatus';
    this.requestId = 0;
  }

  async load(sessionId) {
    const requestId = ++this.requestId;
    this.setStatus('正在读取对话...', 'busy');

    try {
      const data = await this.api.session(sessionId);
      if (requestId !== this.requestId) return;
      this.render(data);
      this.setStatus('');
    } catch (error) {
      if (requestId !== this.requestId) return;
      this.info.innerHTML = '';
      this.messages.innerHTML = '';
      this.sub.textContent = `会话 #${sessionId}`;
      if (error.status === 401) {
        this.onError(error);
        return;
      }
      this.setStatus(error.status === 404 ? '会话不存在或已被清理。' : error.message, 'err');
    }
  }

  render(data) {
    const session = data.session || {};
    this.sub.textContent = `会话 #${session.id} · ${session.device_id || '未知设备'}`;
    this.fillInfo(session, data.message_count ?? 0);
    this.renderMessages(data.messages || [], session);
  }

  fillInfo(session, messageCount) {
    const rows = [
      ['会话 ID', String(session.id ?? '—')],
      ['设备', session.device_id || '—'],
      ['固件版本', session.firmware_version || '—'],
      ['开始时间', formatDateTime(session.started_at)],
      ['结束时间', session.ended_at ? formatDateTime(session.ended_at) : '进行中'],
      ['对话轮次', String(session.turns ?? 0)],
      ['消息条数', String(messageCount)],
    ];

    this.info.innerHTML = '';
    for (const [key, value] of rows) {
      const keyElement = document.createElement('div');
      keyElement.className = 'k';
      keyElement.textContent = key;
      const valueElement = document.createElement('div');
      valueElement.className = 'v';
      valueElement.textContent = value;
      this.info.append(keyElement, valueElement);
    }
  }

  renderMessages(messages, session) {
    this.messages.innerHTML = '';

    if (!messages.length) {
      const empty = document.createElement('p');
      empty.className = 'chat-empty';
      empty.textContent = session.last_text
        ? '这条会话来自旧版本记录，只保存了最后一句：' + session.last_text
        : '没有记录到对话内容。';
      this.messages.appendChild(empty);
      return;
    }

    for (const message of messages) {
      const meta = ROLE_META[message.role] || {
        label: message.role || '系统',
        avatar: '·',
        className: 'chat-assistant',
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
      when.textContent = formatDateTime(message.created_at);
      head.append(who, when);

      const text = document.createElement('p');
      text.textContent = message.content;

      bubble.append(head, text);
      row.append(avatar, bubble);
      this.messages.appendChild(row);
    }
  }

  setStatus(text, kind = '') {
    setStatus(text, kind, this.statusId);
  }
}
