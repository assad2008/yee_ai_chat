import { $, canWrite, setStatus } from '../dom.js';

/**
 * Phase-three admin panel: profiles, scoped grants, short-lived bindings and
 * explicit view/clear operations.  All values are rendered with textContent;
 * no profile data is injected as HTML.
 */
export class ProfilesView {
  constructor(api, onError, getUser) {
    this.api = api;
    this.onError = onError;
    this.getUser = getUser;
    this.profiles = [];
    this.expanded = new Map();
    this.onlineSessions = [];
    this.list = $('profileList');
    this.status = $('profileStatus');
    this.alias = $('newProfileAlias');
    this.stage = $('newProfileStage');
    const create = $('profileCreateBtn');
    const reload = $('profileReloadBtn');
    if (create) {
      create.addEventListener('click', () => this.create());
    }
    if (reload) {
      reload.addEventListener('click', () => this.load());
    }
    const cleanup = $('profileCleanupBtn');
    if (cleanup) {
      cleanup.addEventListener('click', async () => {
        if (!this._writer()) return;
        if (!window.confirm('立即清理已过期授权/绑定，并按当前保留天数清理到期个人记录？')) return;
        try {
          const result = await this.api.cleanupProfiles();
          const removed = result.removed || {};
          const total = Object.values(removed).reduce((a, b) => a + Number(b || 0), 0);
          this._setStatus(
            `清理完成：保留天数 ${result.days}，共移除 ${total} 条记录/过期项，重置 ${result.sessions_reset || 0} 个在线会话。`,
            'ok',
          );
          await this.load();
        } catch (error) {
          this._setStatus('清理失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
    }
  }

  _writer() {
    return canWrite(this.getUser());
  }

  _setStatus(text, kind = '') {
    if (this.status) setStatus(text, kind, 'profileStatus');
  }

  _node(tag, className = '', text = '') {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  _button(text, handler, className = 'ghost small', enabled = true) {
    const button = this._node('button', className, text);
    button.type = 'button';
    button.disabled = !enabled;
    button.addEventListener('click', handler);
    return button;
  }

  async create() {
    if (!this._writer()) return;
    const alias = (this.alias?.value || '').trim();
    if (!alias) {
      this._setStatus('请先填写档案别名。', 'err');
      return;
    }
    try {
      await this.api.createProfile({
        alias,
        stage_id: (this.stage?.value || '').trim(),
      });
      this.alias.value = '';
      this.stage.value = '';
      this._setStatus('档案已创建。下一步授予所需范围并绑定当前设备/会话。', 'ok');
      await this.load();
    } catch (error) {
      this._setStatus('创建失败：' + (error?.message || '请求失败'), 'err');
      this.onError(error);
    }
  }

  async load() {
    if (!this.getUser() || !this.list) return;
    this._setStatus('正在读取档案...', 'busy');
    try {
      const [data, online] = await Promise.all([
        this.api.profiles(),
        this.api.profileOnlineSessions().catch(() => ({ sessions: [] })),
      ]);
      this.profiles = data.profiles || [];
      this.onlineSessions = online.sessions || [];
      this._render();
      this._setStatus(`已加载 ${this.profiles.length} 个档案。`, 'ok');
    } catch (error) {
      this._setStatus('档案读取失败：' + (error?.message || '请求失败'), 'err');
      this.onError(error);
    }
  }

  _scopeRow(profile) {
    const row = this._node('div', 'choices');
    const labels = {
      preferences: '偏好记忆',
      learning: '学习记录',
      story: '故事存档',
      schedule: '日程/待办',
    };
    const boxes = [];
    for (const [key, label] of Object.entries(labels)) {
      const wrap = document.createElement('label');
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.value = key;
      box.checked = Boolean(profile.permissions?.[key]);
      box.disabled = !this._writer();
      boxes.push(box);
      wrap.append(box, document.createTextNode(' ' + label));
      row.append(wrap);
    }
    const save = this._node('button', 'ghost small', '保存授权');
    save.disabled = !this._writer();
    save.addEventListener('click', async () => {
      try {
        for (const box of boxes) {
          await this.api.updateProfilePermissions(profile.id, {
            scope: box.value,
            enabled: box.checked,
          });
        }
        this._setStatus(`已更新档案 #${profile.id} 的授权。`, 'ok');
        await this.load();
      } catch (error) {
        this._setStatus('授权更新失败：' + (error?.message || '请求失败'), 'err');
        this.onError(error);
      }
    });
    row.append(save);
    return row;
  }

  _bindingArea(profile) {
    const area = this._node('div');
    for (const live of this.onlineSessions) {
      if (!live.session_key) continue;
      const line = this._node(
        'div',
        'hint',
        `当前在线会话：${live.device_id || '未知设备'} · ${live.session_key.slice(0, 12)}…`,
      );
      const quick = this._node('button', 'small', '绑定到该在线会话');
      quick.disabled = !this._writer();
      quick.addEventListener('click', async () => {
        try {
          await this.api.bindProfile(profile.id, {
            device_id: live.device_id || undefined,
            session_key: live.session_key,
            ttl_s: 7200,
          });
          this._setStatus(`档案 #${profile.id} 已绑定到当前在线会话。`, 'ok');
          await this.load();
        } catch (error) {
          this._setStatus('绑定失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
      line.append(' ', quick);
      area.append(line);
    }
    const active = profile.bindings || [];
    for (const binding of active) {
      const line = this._node(
        'div',
        'hint',
        `绑定 #${binding.id} · 设备 ${binding.device_id || '—'} · 会话 ${binding.session_key || '—'} · 到期 ${binding.expires_at}`,
      );
      const revoke = this._node('button', 'ghost small', '撤销绑定');
      revoke.disabled = !this._writer();
      revoke.addEventListener('click', async () => {
        try {
          await this.api.revokeProfileBinding(binding.id);
          this._setStatus(`已撤销绑定 #${binding.id}。`, 'ok');
          await this.load();
        } catch (error) {
          this._setStatus('撤销失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
      line.append(' ', revoke);
      area.append(line);
    }
    const row = this._node('div', 'two');
    const device = document.createElement('input');
    device.placeholder = '设备标识 device_id';
    device.maxLength = 120;
    const session = document.createElement('input');
    session.placeholder = '或当前会话 session_key（可只填一个）';
    session.maxLength = 96;
    const ttl = document.createElement('input');
    ttl.type = 'number';
    ttl.min = '30';
    ttl.max = '86400';
    ttl.value = '7200';
    ttl.placeholder = '有效期(秒)';
    for (const input of [device, session, ttl]) {
      input.disabled = !this._writer();
      row.append(input);
    }
    const bind = this._node('button', 'small', '绑定档案');
    bind.disabled = !this._writer();
    bind.addEventListener('click', async () => {
      const payload = { ttl_s: Number(ttl.value || 7200) };
      if (device.value.trim()) payload.device_id = device.value.trim();
      if (session.value.trim()) payload.session_key = session.value.trim();
      if (!payload.device_id && !payload.session_key) {
        this._setStatus('绑定需要设备标识或当前会话标识。', 'err');
        return;
      }
      try {
        await this.api.bindProfile(profile.id, payload);
        this._setStatus(`档案 #${profile.id} 已短时绑定。`, 'ok');
        await this.load();
      } catch (error) {
        this._setStatus('绑定失败：' + (error?.message || '请求失败'), 'err');
        this.onError(error);
      }
    });
    row.append(bind);
    area.append(row);
    return area;
  }

  async _toggleMemory(profile, target) {
    if (this.expanded.has(profile.id)) {
      this.expanded.delete(profile.id);
      target.replaceChildren();
      return;
    }
    try {
      const data = await this.api.profileMemory(profile.id);
      this.expanded.set(profile.id, true);
      const pre = document.createElement('pre');
      pre.className = 'hint';
      pre.style.whiteSpace = 'pre-wrap';
      pre.textContent = JSON.stringify(
        {
          permissions: data.profile?.permissions,
          preferences: data.preferences,
          learning: {
            attempts_count: data.learning?.attempts_count,
            summary: data.learning?.summary,
          },
          stories: (data.stories || []).map((item) => ({
            activity_id: item.activity_id,
            revision: item.revision,
            updated_at: item.updated_at,
          })),
          schedule: (data.schedule || []).map((item) => ({
            id: item.id,
            kind: item.kind,
            summary: item.summary,
            local_date: item.local_date,
            local_time: item.local_time,
            status: item.status,
          })),
        },
        null,
        2,
      );
      const clear = this._node('button', 'ghost small', '清理该档案全部个人记录（保留档案）');
      clear.disabled = !this._writer();
      clear.addEventListener('click', async () => {
        try {
          await this.api.clearProfileMemory(profile.id);
          this._setStatus('已清理该档案的偏好、学习、故事和日程记录。', 'ok');
          this.expanded.delete(profile.id);
          target.replaceChildren();
        } catch (error) {
          this._setStatus('清理失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
      const editor = this._node('div');
      editor.style.marginTop = '10px';
      const prefTitle = this._node('p', 'hint', '偏好（逐键修改/删除）：');
      editor.append(prefTitle);
      const prefs = data.preferences || {};
      for (const [key, value] of Object.entries(prefs)) {
        const line = this._node('div', 'hint', `${key} = ${JSON.stringify(value)} `);
        line.append(
          this._button('删除', async () => {
            try {
              await this.api.deleteProfilePreference(profile.id, key);
              this._setStatus(`已删除偏好 ${key}。`, 'ok');
              this.expanded.delete(profile.id);
              await this.load();
            } catch (error) {
              this._setStatus('删除失败：' + (error?.message || '请求失败'), 'err');
            }
          }, 'ghost small', this._writer()),
        );
        editor.append(line);
      }
      const prefKey = document.createElement('select');
      for (const [key, label] of Object.entries({
        nickname: '称呼', likes: '喜欢的事物', practice_theme: '出题/例子主题', answer_style: '回答风格',
      })) {
        const opt = document.createElement('option');
        opt.value = key;
        opt.textContent = label;
        prefKey.append(opt);
      }
      const prefValue = document.createElement('input');
      prefValue.placeholder = '偏好值（回答风格填 concise）';
      const prefSave = this._button('保存偏好', async () => {
        try {
          await this.api.setProfilePreference(profile.id, prefKey.value, prefValue.value.trim());
          this._setStatus(`已保存偏好 ${prefKey.value}。`, 'ok');
          this.expanded.delete(profile.id);
          await this.load();
        } catch (error) {
          this._setStatus('保存失败：' + (error?.message || '请求失败'), 'err');
        }
      }, 'small', this._writer());
      editor.append(prefKey, prefValue, prefSave);
      const schedTitle = this._node('p', 'hint', '日程/待办（可逐条完成或取消）：');
      editor.append(schedTitle);
      for (const item of (data.schedule || []).filter((x) => x.status === 'active').slice(0, 30)) {
        const line = this._node(
          'div',
          'hint',
          `#${item.id} [${item.kind}] ${item.summary} ${item.local_date || ''} ${item.local_time || ''} `,
        );
        line.append(
          this._button('完成', async () => {
            try {
              await this.api.updateProfileSchedule(profile.id, item.id, { status: 'done' });
              this._setStatus(`已标记 #${item.id} 完成。`, 'ok');
              this.expanded.delete(profile.id);
              await this.load();
            } catch (error) {
              this._setStatus('操作失败：' + (error?.message || '请求失败'), 'err');
            }
          }, 'ghost small', this._writer() && ['todo', 'study_plan'].includes(item.kind)),
          this._button('取消', async () => {
            try {
              await this.api.cancelProfileSchedule(profile.id, item.id);
              this._setStatus(`已取消 #${item.id}。`, 'ok');
              this.expanded.delete(profile.id);
              await this.load();
            } catch (error) {
              this._setStatus('操作失败：' + (error?.message || '请求失败'), 'err');
            }
          }, 'ghost small', this._writer()),
        );
        editor.append(line);
      }
      const todoSummary = document.createElement('input');
      todoSummary.placeholder = '新待办内容';
      const todoDate = document.createElement('input');
      todoDate.type = 'date';
      const todoAdd = this._button('添加待办', async () => {
        if (!todoSummary.value.trim()) return;
        try {
          await this.api.createProfileSchedule(profile.id, {
            kind: 'todo', summary: todoSummary.value.trim(), local_date: todoDate.value || '',
          });
          this._setStatus('待办已添加。', 'ok');
          this.expanded.delete(profile.id);
          await this.load();
        } catch (error) {
          this._setStatus('添加失败：' + (error?.message || '请求失败'), 'err');
        }
      }, 'small', this._writer());
      editor.append(todoSummary, todoDate, todoAdd);
      const courseData = document.createElement('textarea');
      courseData.rows = 3;
      courseData.placeholder =
        '课程表导入 JSON：{"term_start":"2026-09-01","term_end":"2027-01-15","items":[{"weekday":0,"period":1,"summary":"语文"}]} (weekday 0=周一；可加 week_parity/exceptions)';
      courseData.style.width = '100%';
      const courseImport = this._button('导入课程表', async () => {
        try {
          const payload = JSON.parse(courseData.value || '{}');
          const result = await this.api.importCourses(profile.id, payload);
          const saved = (result.results || []).filter((row) => row.ok).length;
          this._setStatus(result.ok ? `课程表已导入 ${saved} 条。` : (result.message || '课程表格式有误'), result.ok ? 'ok' : 'err');
          this.expanded.delete(profile.id);
          await this.load();
        } catch (error) {
          this._setStatus('导入失败：' + (error?.message || '请求失败'), 'err');
        }
      }, 'small', this._writer());
      editor.append(courseData, courseImport);
      target.replaceChildren(pre, clear, editor);
    } catch (error) {
      this._setStatus('读取档案内容失败：' + (error?.message || '请求失败'), 'err');
      this.onError(error);
    }
  }

  _render() {
    this.list.replaceChildren();
    if (!this.profiles.length) {
      this.list.append(this._node('p', 'hint', '还没有个人档案。'));
      return;
    }
    for (const profile of this.profiles) {
      const card = this._node('section', 'card');
      card.style.marginBottom = '10px';
      const head = this._node('div', 'card-head-row');
      const title = this._node(
        'h2',
        '',
        `#${profile.id} ${profile.alias}${profile.enabled ? '' : '（已停用）'}`,
      );
      head.append(title);
      const actions = this._node('div', 'card-foot');
      const toggle = this._node('button', 'ghost small', profile.enabled ? '停用档案' : '启用档案');
      toggle.disabled = !this._writer();
      toggle.addEventListener('click', async () => {
        try {
          await this.api.updateProfile(profile.id, { enabled: !profile.enabled });
          await this.load();
        } catch (error) {
          this._setStatus('更新失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
      const inspect = this._node('button', 'ghost small', '查看/清理记录');
      inspect.addEventListener('click', () => {
        const target = card.querySelector('[data-memory]');
        void this._toggleMemory(profile, target);
      });
      const exportBtn = this._node('button', 'ghost small', '导出 JSON');
      exportBtn.addEventListener('click', async () => {
        try {
          const data = await this.api.exportProfile(profile.id);
          const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
          const url = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = url;
          a.download = `profile-${profile.id}-export.json`;
          document.body.appendChild(a);
          a.click();
          a.remove();
          URL.revokeObjectURL(url);
          this._setStatus(`档案 #${profile.id} 已导出。`, 'ok');
        } catch (error) {
          this._setStatus('导出失败：' + (error?.message || '请求失败'), 'err');
        }
      });
      const del = this._node('button', 'ghost small', '删除档案');
      del.disabled = !this._writer();
      del.addEventListener('click', async () => {
        if (!window.confirm(`确定删除档案 #${profile.id} 及其全部个人记录吗？`)) return;
        try {
          await this.api.deleteProfile(profile.id);
          this._setStatus(`档案 #${profile.id} 已删除。`, 'ok');
          await this.load();
        } catch (error) {
          this._setStatus('删除失败：' + (error?.message || '请求失败'), 'err');
          this.onError(error);
        }
      });
      actions.append(toggle, inspect, exportBtn, del);
      head.append(actions);
      const desc = this._node(
        'p',
        'hint',
        `学段 ${profile.stage_id || '未指定'} · 尝试 ${profile.attempts_count ?? '—'} 条 · 存档 ${profile.saves_count ?? '—'} 份 · 日程 ${profile.schedule_count ?? '—'} 条`,
      );
      const permTitle = this._node('p', 'hint', '分项授权：');
      const memory = this._node('div');
      memory.dataset.memory = '1';
      card.append(head, desc, permTitle, this._scopeRow(profile), this._bindingArea(profile), memory);
      this.list.append(card);
    }
  }
}
