import {
  $,
  badge,
  canWrite,
  fillKv,
  openConfirmModal,
  setStatus,
  statusDot,
  toast,
} from '../dom.js';
import {
  devicePatch,
  formatDateTime,
  rateHint,
  sortedUnique,
  toolLabel,
} from '../format.js';

const PAGE_SIZE = 12;

const ALLOWED_KEYS = new Set([
  'voice',
  'speech_rate',
  'volume',
  'nls_tts_pitch',
  'stage_id',
  'greeting_text',
  'idle_timeout_s',
  'max_history',
  'default_city',
  'timezone',
  'llm_model',
  'llm_temperature',
  'thinking',
  'tools_enabled',
  'disabled_tools',
]);

/** Device list with search/filter/pagination and right-side sparse-override drawer. */
export class DeviceView {
  constructor(api, onError, getUser) {
    this.api = api;
    this.onError = onError;
    this.getUser = getUser;

    this.list = [];
    this.current = null;
    this.page = 0;
    this.requestSeq = 0;
    this.dirty = false;
    this.edits = {};
    this.revealedToken = '';
    this.previousFocus = null;

    this.drawer = $('deviceDrawer');
    this.searchInput = $('deviceSearch');
    this.stateFilter = $('deviceStateFilter');

    $('deviceAddBtn').addEventListener('click', () => this.openCreateDialog());
    $('deviceFilterReset').addEventListener('click', () => {
      this.searchInput.value = '';
      this.stateFilter.value = 'all';
      this.page = 0;
      this.renderList();
    });
    this.searchInput.addEventListener('input', () => {
      this.page = 0;
      this.renderList();
    });
    this.stateFilter.addEventListener('change', () => {
      this.page = 0;
      this.renderList();
    });
    $('devicePrevBtn').addEventListener('click', () => {
      if (this.page > 0) {
        this.page -= 1;
        this.renderList();
      }
    });
    $('deviceNextBtn').addEventListener('click', () => {
      this.page += 1;
      this.renderList();
    });

    if (this.drawer) {
      this.drawer.addEventListener('cancel', (event) => {
        event.preventDefault();
        this.closeDrawer();
      });
    }
  }

  _statusKind(device) {
    if (!device.enabled) return 'disabled';
    if (device.online) return 'online';
    if (!device.last_seen_at && !device.last_connected_at) return 'never';
    return 'offline';
  }

  _statusNode(device) {
    const kind = this._statusKind(device);
    if (kind === 'disabled') return statusDot('已停用', 'err');
    if (kind === 'online') return statusDot('在线', 'ok');
    if (kind === 'never') return statusDot('从未接入', '');
    return statusDot('离线', '');
  }

  async load(openDevicePk = null) {
    const writer = canWrite(this.getUser());
    $('deviceAddBtn').hidden = !writer;

    try {
      const data = await this.api.devices();
      this.list = data.devices || [];
      this.renderList();
      if (openDevicePk) {
        await this.select(openDevicePk);
      }
    } catch (error) {
      this.onError(error);
    }
  }

  updatePresence({ seen, total, online }) {
    if (total !== this.list.length) return this.load();
    for (const device of this.list) {
      const active = Object.hasOwn(seen, device.id);
      if (active && seen[device.id]) device.last_seen_at = seen[device.id];
      device.online = active;

      const row = $('deviceRows').querySelector(`tr[data-device-id="${device.id}"]`);
      if (!row) continue;
      row.cells[1].replaceChildren(this._statusNode(device));
      row.cells[5].textContent = device.last_seen_at
        ? formatDateTime(device.last_seen_at)
        : '从未接入';
    }
    const onlineBadge = $('deviceOnlineBadge');
    if (onlineBadge) {
      onlineBadge.replaceChildren(
        statusDot(`${online} / ${total} 在线`, online > 0 ? 'ok' : ''),
      );
    }
  }

  renderList() {
    const tbody = $('deviceRows');
    tbody.replaceChildren();

    const query = this.searchInput.value.trim().toLowerCase();
    const filter = this.stateFilter.value;
    const filtered = this.list.filter((device) => {
      if (filter !== 'all' && this._statusKind(device) !== filter) return false;
      if (!query) return true;
      return (
        String(device.name || '').toLowerCase().includes(query) ||
        String(device.device_id || '').toLowerCase().includes(query)
      );
    });

    const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    this.page = Math.max(0, Math.min(this.page, totalPages - 1));
    const slice = filtered.slice(this.page * PAGE_SIZE, this.page * PAGE_SIZE + PAGE_SIZE);

    if (!slice.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 7;
      cell.className = 'empty';
      cell.textContent = this.list.length
        ? '没有匹配的设备，请调整筛选条件。'
        : '还没有注册设备。点击右上角“添加设备”生成专属 Token。';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const device of slice) {
        const tr = document.createElement('tr');
        tr.dataset.deviceId = String(device.id);
        tr.className = 'clickable';
        if (this.current && this.current.device.id === device.id) {
          tr.classList.add('selected');
        }

        const nameTd = document.createElement('td');
        nameTd.className = 'cell-primary';
        const strong = document.createElement('strong');
        strong.textContent = device.name;
        const small = document.createElement('small');
        small.className = 'mono';
        small.textContent = device.device_id;
        nameTd.append(strong, small);

        const stateTd = document.createElement('td');
        stateTd.dataset.label = '状态';
        stateTd.appendChild(this._statusNode(device));

        const roleTd = document.createElement('td');
        roleTd.dataset.label = '角色模板';
        roleTd.textContent = device.effective?.stage_name || device.effective?.stage_id || '—';

        const voiceTd = document.createElement('td');
        voiceTd.dataset.label = '音色';
        voiceTd.textContent = device.effective?.voice || '—';

        const srcTd = document.createElement('td');
        srcTd.dataset.label = '配置来源';
        const count = Number(device.override_count || 0);
        srcTd.appendChild(
          count ? badge(`独立 ${count} 项`, 'ok') : badge('继承全局', 'neutral'),
        );

        const seenTd = document.createElement('td');
        seenTd.dataset.label = '最近活跃';
        seenTd.textContent = device.last_seen_at
          ? formatDateTime(device.last_seen_at)
          : '从未接入';

        const actTd = document.createElement('td');
        actTd.dataset.label = '操作';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'link-btn';
        btn.textContent = canWrite(this.getUser()) ? '配置 →' : '查看 →';
        btn.addEventListener('click', (event) => {
          event.stopPropagation();
          this.previousFocus = btn;
          this.select(device.id);
        });
        actTd.appendChild(btn);

        tr.append(nameTd, stateTd, roleTd, voiceTd, srcTd, seenTd, actTd);
        tr.addEventListener('click', () => {
          this.previousFocus = btn;
          this.select(device.id);
        });
        tbody.appendChild(tr);
      }
    }

    const online = this.list.filter((d) => d.online).length;
    const onlineBadge = $('deviceOnlineBadge');
    if (onlineBadge) {
      onlineBadge.replaceChildren(
        statusDot(`${online} / ${this.list.length} 在线`, online > 0 ? 'ok' : ''),
      );
    }
    $('deviceListHint').textContent =
      `共 ${filtered.length} 台设备（总计 ${this.list.length} 台）· 在线状态每 5 秒刷新`;
    $('devicePageLabel').textContent = `${this.page + 1} / ${totalPages}`;
    $('devicePrevBtn').disabled = this.page <= 0;
    $('deviceNextBtn').disabled = this.page + 1 >= totalPages;
  }

  async openCreateDialog() {
    if (!canWrite(this.getUser())) return;
    const dialog = $('modalDialog');
    dialog.replaceChildren();

    const head = document.createElement('div');
    head.className = 'dialog-head';
    const title = document.createElement('h2');
    title.id = 'modalTitle';
    title.textContent = '添加设备';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-btn';
    closeBtn.setAttribute('aria-label', '关闭');
    closeBtn.textContent = '×';
    closeBtn.style.fontSize = '22px';
    head.append(title, closeBtn);

    const form = document.createElement('div');
    form.className = 'form';

    const nameField = document.createElement('div');
    nameField.className = 'field';
    const nameLabel = document.createElement('label');
    nameLabel.setAttribute('for', 'newDeviceName');
    nameLabel.textContent = '设备名称';
    const nameInput = document.createElement('input');
    nameInput.id = 'newDeviceName';
    nameInput.maxLength = 40;
    nameInput.placeholder = '例如：书房小艾';
    nameField.append(nameLabel, nameInput);

    const idField = document.createElement('div');
    idField.className = 'field';
    const idLabel = document.createElement('label');
    idLabel.setAttribute('for', 'newDeviceId');
    idLabel.textContent = '设备 ID（可选）';
    const idInput = document.createElement('input');
    idInput.id = 'newDeviceId';
    idInput.className = 'mono';
    idInput.maxLength = 64;
    idInput.spellcheck = false;
    idInput.placeholder = '留空自动生成，例如 dev-1a2b3c4d';
    idField.append(idLabel, idInput);

    const status = document.createElement('div');
    status.className = 'status';
    status.id = 'createDeviceStatus';

    const actions = document.createElement('div');
    actions.className = 'actions';
    actions.style.justifyContent = 'flex-end';
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'ghost';
    cancelBtn.textContent = '取消';
    const submitBtn = document.createElement('button');
    submitBtn.type = 'button';
    submitBtn.textContent = '生成 Token 并添加';
    actions.append(cancelBtn, submitBtn);

    form.append(nameField, idField, status, actions);
    dialog.append(head, form);

    const close = () => {
      if (dialog.open) dialog.close();
      dialog.replaceChildren();
    };
    closeBtn.addEventListener('click', close);
    cancelBtn.addEventListener('click', close);

    submitBtn.addEventListener('click', async () => {
      const name = nameInput.value.trim();
      if (!name) {
        setStatus('请输入设备名称。', 'err', 'createDeviceStatus');
        nameInput.focus();
        return;
      }
      const payload = { name };
      const devId = idInput.value.trim();
      if (devId) payload.device_id = devId;

      submitBtn.disabled = true;
      setStatus('正在创建...', 'busy', 'createDeviceStatus');
      try {
        const data = await this.api.createDevice(payload);
        close();
        await this.load();
        await this.select(data.device.id, data.device.token || '');
        toast('设备已添加，请及时复制设备 Token。');
      } catch (error) {
        if (error.status === 401) {
          close();
          this.onError(error);
        } else {
          setStatus(error.message, 'err', 'createDeviceStatus');
        }
      } finally {
        submitBtn.disabled = false;
      }
    });

    dialog.showModal();
    nameInput.focus();
  }

  async select(devicePk, oneTimeToken = '') {
    if (this.dirty) {
      const ok = await openConfirmModal({
        title: '放弃未保存修改？',
        message: '当前设备有未保存的配置变更，切换后将丢失草稿。',
        confirmText: '放弃修改',
        danger: true,
      });
      if (!ok) return;
    }

    const seq = ++this.requestSeq;
    try {
      const data = await this.api.device(devicePk);
      if (seq !== this.requestSeq) return;
      this.revealedToken = oneTimeToken || '';
      this.renderDrawer(data);
      this.renderList();
    } catch (error) {
      if (seq !== this.requestSeq) return;
      this.onError(error);
    }
  }

  clearSensitiveMemory() {
    this.revealedToken = '';
    this.dirty = false;
    this.edits = {};
    this.current = null;
    if (this.drawer && this.drawer.open) {
      this.drawer.close();
      this.drawer.replaceChildren();
    }
  }

  async closeDrawer(force = false) {
    if (!force && this.dirty) {
      const ok = await openConfirmModal({
        title: '放弃未保存修改？',
        message: '当前设备抽屉有未保存的配置变更，确定关闭吗？',
        confirmText: '放弃并关闭',
        danger: true,
      });
      if (!ok) return false;
    }
    this.revealedToken = '';
    this.dirty = false;
    this.edits = {};
    this.current = null;
    if (this.drawer && this.drawer.open) {
      this.drawer.close();
      this.drawer.replaceChildren();
    }
    this.renderList();
    if (this.previousFocus && typeof this.previousFocus.focus === 'function') {
      this.previousFocus.focus();
      this.previousFocus = null;
    }
    return true;
  }

  _initEdits(device) {
    const overrides = device.overrides || {};
    const defaults = this.current.defaults || {};
    const edits = {};
    for (const key of ALLOWED_KEYS) {
      const isOverride = Object.hasOwn(overrides, key);
      edits[key] = {
        mode: isOverride ? 'override' : 'inherit',
        value: isOverride ? overrides[key] : defaults[key],
      };
      if (key === 'disabled_tools') {
        edits[key].value = sortedUnique(edits[key].value || []);
      }
    }
    this.edits = edits;
    this.dirty = false;
  }

  _recalcDirty() {
    const patch = devicePatch(
      this.current?.device?.overrides || {},
      this.edits,
      ALLOWED_KEYS,
    );
    this.dirty = Object.keys(patch).length > 0;
    const saveBtn = $('drawerSaveBtn');
    if (saveBtn) saveBtn.disabled = !this.dirty || !canWrite(this.getUser());
    return patch;
  }

  _makeFieldCard({ key, label, hintText = '', controlBuilder }) {
    const defaults = this.current.defaults || {};
    const writer = canWrite(this.getUser());

    const wrap = document.createElement('div');
    wrap.className = 'override-field';
    wrap.dataset.key = key;

    const head = document.createElement('div');
    head.className = 'override-head';
    const title = document.createElement('label');
    title.textContent = label;

    const ctrl = document.createElement('div');
    ctrl.className = 'override-ctrl';
    const stateTag = badge('继承全局', 'neutral');
    const resetLink = document.createElement('button');
    resetLink.type = 'button';
    resetLink.className = 'link-btn';
    resetLink.style.fontSize = '12px';
    resetLink.textContent = '恢复继承';
    if (!writer) resetLink.hidden = true;
    ctrl.append(stateTag, resetLink);
    head.append(title, ctrl);

    const body = document.createElement('div');
    const syncState = (updateInput) => {
      const edit = this.edits[key];
      const isOv = edit.mode === 'override';
      wrap.classList.toggle('is-override', isOv);
      stateTag.className = 'badge ' + (isOv ? 'ok' : 'neutral');
      stateTag.textContent = isOv ? '设备覆盖' : '继承全局';
      resetLink.hidden = !writer || !isOv;
      if (updateInput) updateInput(isOv ? edit.value : defaults[key], isOv);
      this._recalcDirty();
    };

    const updateInput = controlBuilder({
      getValue: () => (this.edits[key].mode === 'override' ? this.edits[key].value : defaults[key]),
      defaultValue: defaults[key],
      disabled: !writer,
      onChange: (nextVal) => {
        this.edits[key] = { mode: 'override', value: nextVal };
        syncState(null);
      },
      container: body,
    });

    resetLink.addEventListener('click', () => {
      this.edits[key] = {
        mode: 'inherit',
        value: key === 'disabled_tools' ? sortedUnique(defaults[key]) : defaults[key],
      };
      syncState(updateInput);
    });

    syncState(updateInput);
    wrap.append(head, body);
    if (hintText) {
      const hint = document.createElement('p');
      hint.className = 'hint';
      hint.textContent = hintText;
      wrap.appendChild(hint);
    }
    return wrap;
  }

  renderDrawer(data) {
    this.current = data;
    this._initEdits(data.device);
    const device = data.device;
    const writer = canWrite(this.getUser());
    const voices = data.voices || [];
    const stages = data.stages || data.presets || [];
    const tools = data.tools || [];

    this.drawer.replaceChildren();

    const head = document.createElement('div');
    head.className = 'dialog-head';
    const titleWrap = document.createElement('div');
    const title = document.createElement('h2');
    title.id = 'deviceDrawerTitle';
    title.textContent = device.name;
    const sub = document.createElement('p');
    sub.className = 'hint mono';
    sub.style.marginTop = '2px';
    sub.textContent = device.device_id;
    titleWrap.append(title, sub);

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-btn';
    closeBtn.setAttribute('aria-label', '关闭抽屉');
    closeBtn.textContent = '×';
    closeBtn.style.fontSize = '24px';
    closeBtn.addEventListener('click', () => this.closeDrawer());
    head.append(titleWrap, closeBtn);

    const stack = document.createElement('div');
    stack.className = 'stack dense';

    // Legacy firmware notice
    if (device.legacy_prompt_ignored) {
      const legacy = document.createElement('div');
      legacy.className = 'notice warn';
      legacy.textContent = '旧版自定义提示词已忽略，请改选审核角色模板。';
      stack.appendChild(legacy);
    }

    // Basic info
    const infoCard = document.createElement('div');
    infoCard.className = 'slab';
    const infoKv = document.createElement('div');
    infoKv.className = 'kv compact';
    fillKv(infoKv, [
      ['状态', this._statusNode(device)],
      ['固件版本', device.firmware_version || '—'],
      ['最近活跃', device.last_seen_at ? formatDateTime(device.last_seen_at) : '从未接入'],
      ['最后连接', device.last_connected_at ? formatDateTime(device.last_connected_at) : '—'],
      ['最近 IP / 建连', `${device.last_ip || '—'} / ${device.connect_count || 0} 次`],
      ['覆盖项数', `${device.override_count || 0} 项`],
    ]);
    infoCard.appendChild(infoKv);
    stack.appendChild(infoCard);

    if (writer) {
      const tip = document.createElement('div');
      tip.className = 'notice';
      tip.textContent = '仅提交实际修改的字段；点「恢复继承」只清除该项覆盖，不影响其他设备覆盖。';
      stack.appendChild(tip);
    } else {
      const tip = document.createElement('div');
      tip.className = 'readonly-note';
      tip.textContent = '当前账号为只读权限，仅可查看脱敏后的设备信息与配置。';
      stack.appendChild(tip);
    }

    // Section 1: 角色与语音
    const sec1 = document.createElement('h3');
    sec1.textContent = '角色与语音';
    stack.appendChild(sec1);

    stack.appendChild(
      this._makeFieldCard({
        key: 'stage_id',
        label: '角色模板',
        controlBuilder: ({ getValue, disabled, onChange, container }) => {
          const sel = document.createElement('select');
          sel.disabled = disabled;
          for (const st of stages) {
            const opt = document.createElement('option');
            opt.value = st.id;
            opt.textContent = st.name;
            sel.appendChild(opt);
          }
          sel.addEventListener('change', () => onChange(sel.value));
          container.appendChild(sel);
          return (val) => { sel.value = val || ''; };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'voice',
        label: '音色',
        controlBuilder: ({ disabled, onChange, container }) => {
          const sel = document.createElement('select');
          sel.disabled = disabled;
          for (const v of voices) {
            const opt = document.createElement('option');
            opt.value = v.id;
            opt.textContent = `${v.name} · ${v.desc}`;
            sel.appendChild(opt);
          }
          sel.addEventListener('change', () => onChange(sel.value));
          container.appendChild(sel);
          return (val) => { sel.value = val || ''; };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'speech_rate',
        label: '语速（-500 ~ 500）',
        controlBuilder: ({ disabled, onChange, container }) => {
          const line = document.createElement('div');
          line.className = 'range-line';
          const input = document.createElement('input');
          input.type = 'range';
          input.min = '-500';
          input.max = '500';
          input.step = '10';
          input.disabled = disabled;
          const out = document.createElement('span');
          out.className = 'hint mono';
          input.addEventListener('input', () => {
            const n = Number(input.value);
            out.textContent = `${n} · ${rateHint(n)}`;
            onChange(n);
          });
          line.append(input, out);
          container.appendChild(line);
          return (val) => {
            const n = Number(val ?? 0);
            input.value = String(n);
            out.textContent = `${n} · ${rateHint(n)}`;
          };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'volume',
        label: 'TTS 合成音量（0 ~ 100）',
        hintText: '仅影响服务端语音合成音量，与设备硬件扬声器音量相互独立。',
        controlBuilder: ({ disabled, onChange, container }) => {
          const line = document.createElement('div');
          line.className = 'range-line';
          const input = document.createElement('input');
          input.type = 'range';
          input.min = '0';
          input.max = '100';
          input.step = '1';
          input.disabled = disabled;
          const out = document.createElement('span');
          out.className = 'hint mono';
          input.addEventListener('input', () => {
            const n = Number(input.value);
            out.textContent = String(n);
            onChange(n);
          });
          line.append(input, out);
          container.appendChild(line);
          return (val) => {
            const n = Number(val ?? 50);
            input.value = String(n);
            out.textContent = String(n);
          };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'nls_tts_pitch',
        label: 'TTS 音调（-500 ~ 500）',
        controlBuilder: ({ disabled, onChange, container }) => {
          const line = document.createElement('div');
          line.className = 'range-line';
          const input = document.createElement('input');
          input.type = 'range';
          input.min = '-500';
          input.max = '500';
          input.step = '10';
          input.disabled = disabled;
          const out = document.createElement('span');
          out.className = 'hint mono';
          input.addEventListener('input', () => {
            const n = Number(input.value);
            out.textContent = String(n);
            onChange(n);
          });
          line.append(input, out);
          container.appendChild(line);
          return (val) => {
            const n = Number(val ?? 0);
            input.value = String(n);
            out.textContent = String(n);
          };
        },
      }),
    );

    // Section 2: 对话与模型
    const sec2 = document.createElement('h3');
    sec2.style.marginTop = '6px';
    sec2.textContent = '对话与模型';
    stack.appendChild(sec2);

    stack.appendChild(
      this._makeFieldCard({
        key: 'greeting_text',
        label: '欢迎语',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.maxLength = 200;
          input.disabled = disabled;
          input.placeholder = '留空表示不播放欢迎语';
          input.addEventListener('input', () => onChange(input.value.trim()));
          container.appendChild(input);
          return (val) => { input.value = val ?? ''; };
        },
      }),
    );

    const grid2 = document.createElement('div');
    grid2.className = 'field-row';
    grid2.appendChild(
      this._makeFieldCard({
        key: 'idle_timeout_s',
        label: '空闲结束（秒）',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.type = 'number';
          input.min = '0';
          input.max = '600';
          input.disabled = disabled;
          input.addEventListener('input', () => onChange(Number(input.value)));
          container.appendChild(input);
          return (val) => { input.value = String(val ?? 30); };
        },
      }),
    );
    grid2.appendChild(
      this._makeFieldCard({
        key: 'max_history',
        label: '历史轮数',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.type = 'number';
          input.min = '1';
          input.max = '50';
          input.disabled = disabled;
          input.addEventListener('input', () => onChange(Number(input.value)));
          container.appendChild(input);
          return (val) => { input.value = String(val ?? 12); };
        },
      }),
    );
    grid2.appendChild(
      this._makeFieldCard({
        key: 'default_city',
        label: '默认城市',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.maxLength = 40;
          input.disabled = disabled;
          input.addEventListener('input', () => onChange(input.value.trim()));
          container.appendChild(input);
          return (val) => { input.value = val ?? ''; };
        },
      }),
    );
    grid2.appendChild(
      this._makeFieldCard({
        key: 'timezone',
        label: '时区',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.className = 'mono';
          input.maxLength = 64;
          input.disabled = disabled;
          input.addEventListener('input', () => onChange(input.value.trim()));
          container.appendChild(input);
          return (val) => { input.value = val ?? ''; };
        },
      }),
    );
    stack.appendChild(grid2);

    stack.appendChild(
      this._makeFieldCard({
        key: 'llm_model',
        label: '大模型名称',
        controlBuilder: ({ disabled, onChange, container }) => {
          const input = document.createElement('input');
          input.className = 'mono';
          input.maxLength = 80;
          input.disabled = disabled;
          input.addEventListener('input', () => onChange(input.value.trim()));
          container.appendChild(input);
          return (val) => { input.value = val ?? ''; };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'llm_temperature',
        label: '温度（0 ~ 2）',
        controlBuilder: ({ disabled, onChange, container }) => {
          const line = document.createElement('div');
          line.className = 'range-line';
          const input = document.createElement('input');
          input.type = 'range';
          input.min = '0';
          input.max = '2';
          input.step = '0.05';
          input.disabled = disabled;
          const out = document.createElement('span');
          out.className = 'hint mono';
          input.addEventListener('input', () => {
            const n = Number(input.value);
            out.textContent = n.toFixed(2);
            onChange(n);
          });
          line.append(input, out);
          container.appendChild(line);
          return (val) => {
            const n = Number(val ?? 0.7);
            input.value = String(n);
            out.textContent = n.toFixed(2);
          };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'thinking',
        label: '模型思考模式',
        controlBuilder: ({ disabled, onChange, container }) => {
          const lbl = document.createElement('label');
          lbl.className = 'toggle';
          const span = document.createElement('span');
          span.textContent = '开启思考（更严谨但延迟更高）';
          const sw = document.createElement('input');
          sw.type = 'checkbox';
          sw.className = 'switch';
          sw.disabled = disabled;
          sw.addEventListener('change', () => onChange(sw.checked));
          lbl.append(span, sw);
          container.appendChild(lbl);
          return (val) => { sw.checked = Boolean(val); };
        },
      }),
    );

    // Section 3: 工具控制
    const sec3 = document.createElement('h3');
    sec3.style.marginTop = '6px';
    sec3.textContent = '工具设置';
    stack.appendChild(sec3);

    stack.appendChild(
      this._makeFieldCard({
        key: 'tools_enabled',
        label: '工具总开关',
        controlBuilder: ({ disabled, onChange, container }) => {
          const lbl = document.createElement('label');
          lbl.className = 'toggle';
          const span = document.createElement('span');
          span.textContent = '允许该设备调用服务端工具';
          const sw = document.createElement('input');
          sw.type = 'checkbox';
          sw.className = 'switch';
          sw.disabled = disabled;
          sw.addEventListener('change', () => onChange(sw.checked));
          lbl.append(span, sw);
          container.appendChild(lbl);
          return (val) => { sw.checked = Boolean(val); };
        },
      }),
    );

    stack.appendChild(
      this._makeFieldCard({
        key: 'disabled_tools',
        label: '禁用工具清单',
        hintText: '勾选表示禁用。保存时会保留当前目录以外的已有禁用项。',
        controlBuilder: ({ disabled, onChange, container }) => {
          const grid = document.createElement('div');
          grid.className = 'stack dense';
          const boxes = new Map();
          const currentCatalog = new Set(tools.map((t) => t.name));

          const emit = () => {
            const existing = this.edits.disabled_tools.value || [];
            const preserved = existing.filter((name) => !currentCatalog.has(name));
            const picked = [];
            for (const [name, box] of boxes) {
              if (box.checked) picked.push(name);
            }
            onChange(sortedUnique([...preserved, ...picked]));
          };

          if (!tools.length) {
            const empty = document.createElement('p');
            empty.className = 'hint';
            empty.textContent = data.tools_available
              ? '当前没有注册工具。'
              : '服务端未注册工具（AGENT_TOOLS=0 或 mock 模式）。';
            grid.appendChild(empty);
          } else {
            for (const tool of tools) {
              const row = document.createElement('label');
              row.className = 'check-row';
              row.style.fontSize = '13px';
              const box = document.createElement('input');
              box.type = 'checkbox';
              box.disabled = disabled;
              box.addEventListener('change', emit);
              const text = document.createElement('span');
              text.textContent = `${toolLabel(tool.name)} (${tool.name})`;
              row.append(box, text);
              boxes.set(tool.name, box);
              grid.appendChild(row);
            }
          }
          container.appendChild(grid);
          return (val) => {
            const set = new Set(val || []);
            for (const [name, box] of boxes) {
              box.checked = set.has(name);
            }
          };
        },
      }),
    );

    // Status & Save Actions
    const status = document.createElement('div');
    status.id = 'deviceConfigStatus';
    status.className = 'status';
    status.setAttribute('role', 'status');
    status.setAttribute('aria-live', 'polite');
    stack.appendChild(status);

    if (writer) {
      const actionBar = document.createElement('div');
      actionBar.className = 'form-actions';
      actionBar.style.marginTop = '4px';

      const resetAllBtn = document.createElement('button');
      resetAllBtn.type = 'button';
      resetAllBtn.className = 'link-btn danger';
      resetAllBtn.textContent = '全部恢复继承';
      resetAllBtn.addEventListener('click', () => this.resetConfig());

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.id = 'drawerSaveBtn';
      saveBtn.disabled = true;
      saveBtn.textContent = '保存设备配置';
      saveBtn.addEventListener('click', () => this.save());

      actionBar.append(resetAllBtn, saveBtn);
      stack.appendChild(actionBar);
    }

    // Credentials section (controlled reveal)
    const credDetails = document.createElement('details');
    credDetails.style.marginTop = '6px';
    if (this.revealedToken) credDetails.open = true;
    const credSum = document.createElement('summary');
    credSum.textContent = '设备凭据与状态';
    credDetails.appendChild(credSum);

    const credBody = document.createElement('div');
    credBody.className = 'stack dense';

    const tokenBox = document.createElement('div');
    tokenBox.className = 'token-box';
    const tokenCode = document.createElement('code');
    tokenCode.id = 'drawerTokenValue';
    tokenCode.textContent = this.revealedToken || device.token_masked || '—';
    tokenBox.appendChild(tokenCode);

    if (writer) {
      const showBtn = document.createElement('button');
      showBtn.type = 'button';
      showBtn.className = 'ghost small';
      showBtn.textContent = this.revealedToken ? '隐藏' : '查看';
      showBtn.addEventListener('click', async () => {
        if (this.revealedToken) {
          this.revealedToken = '';
          tokenCode.textContent = device.token_masked || '—';
          showBtn.textContent = '查看';
          return;
        }
        showBtn.disabled = true;
        try {
          const res = await this.api.revealDeviceToken(device.id);
          this.revealedToken = res.token || '';
          tokenCode.textContent = this.revealedToken || device.token_masked || '—';
          showBtn.textContent = '隐藏';
          setStatus('已受控显示完整 Token，关闭抽屉后自动清除。', 'ok', 'deviceTokenStatus');
        } catch (error) {
          if (error.status === 401) this.onError(error);
          else setStatus(error.message, 'err', 'deviceTokenStatus');
        } finally {
          showBtn.disabled = false;
        }
      });

      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'ghost small';
      copyBtn.textContent = '复制';
      copyBtn.addEventListener('click', async () => {
        try {
          if (!this.revealedToken) {
            const res = await this.api.revealDeviceToken(device.id);
            this.revealedToken = res.token || '';
            tokenCode.textContent = this.revealedToken;
            showBtn.textContent = '隐藏';
          }
          await this._copyText(this.revealedToken);
          setStatus('Token 已复制到剪贴板。', 'ok', 'deviceTokenStatus');
        } catch (error) {
          if (error.status === 401) this.onError(error);
          else setStatus(error.message || '复制失败，请手动选中复制。', 'err', 'deviceTokenStatus');
        }
      });

      const regenBtn = document.createElement('button');
      regenBtn.type = 'button';
      regenBtn.className = 'ghost small danger';
      regenBtn.textContent = '重新生成';
      regenBtn.addEventListener('click', () => this.regenerateToken(tokenCode, showBtn));

      tokenBox.append(showBtn, copyBtn, regenBtn);
    }

    const tokenHint = document.createElement('p');
    tokenHint.className = 'hint';
    tokenHint.textContent = '常规列表与详情不返回明文 Token；重新生成会使旧 Token 立即失效。';
    const tokenStatus = document.createElement('div');
    tokenStatus.id = 'deviceTokenStatus';
    tokenStatus.className = 'status';

    credBody.append(tokenBox, tokenHint, tokenStatus);

    if (writer) {
      const hr = document.createElement('hr');
      hr.style.margin = '6px 0';
      const ops = document.createElement('div');
      ops.className = 'actions';
      ops.style.justifyContent = 'space-between';

      const toggleBtn = document.createElement('button');
      toggleBtn.type = 'button';
      toggleBtn.className = 'ghost small';
      toggleBtn.textContent = device.enabled ? '停用设备' : '启用设备';
      toggleBtn.addEventListener('click', () => this.toggleEnabled());

      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'ghost small danger';
      delBtn.textContent = '删除设备';
      delBtn.addEventListener('click', () => this.remove());

      ops.append(toggleBtn, delBtn);
      credBody.append(hr, ops);
    }

    credDetails.appendChild(credBody);
    stack.appendChild(credDetails);

    this.drawer.append(head, stack);
    if (!this.drawer.open) this.drawer.showModal();
    this.drawer.scrollTop = 0;
  }

  async save() {
    if (!this.current || !canWrite(this.getUser())) return;
    const patch = this._recalcDirty();
    if (!Object.keys(patch).length) {
      setStatus('没有变更。', '', 'deviceConfigStatus');
      return;
    }

    const saveBtn = $('drawerSaveBtn');
    saveBtn.disabled = true;
    setStatus('正在保存...', 'busy', 'deviceConfigStatus');
    try {
      const res = await this.api.updateDeviceConfig(this.current.device.id, patch);
      this.current.device = res.device;
      this._syncListItem(res.device);
      this.renderDrawer(this.current);
      this.renderList();
      setStatus('已保存，下一次对话生效。', 'ok', 'deviceConfigStatus');
    } catch (error) {
      if (error.status === 401) {
        this.closeDrawer(true);
        this.onError(error);
      } else {
        setStatus(error.message, 'err', 'deviceConfigStatus');
        saveBtn.disabled = false;
      }
    }
  }

  async resetConfig() {
    if (!this.current || !canWrite(this.getUser())) return;
    const ok = await openConfirmModal({
      title: '全部恢复继承全局？',
      message: `清空设备「${this.current.device.name}」的全部独立覆盖设置，恢复跟随全局配置。`,
      confirmText: '恢复继承',
      danger: true,
    });
    if (!ok) return;

    setStatus('正在恢复继承...', 'busy', 'deviceConfigStatus');
    try {
      const res = await this.api.updateDeviceConfig(this.current.device.id, { reset: true });
      this.current.device = res.device;
      this._syncListItem(res.device);
      this.renderDrawer(this.current);
      this.renderList();
      setStatus('已清空全部覆盖，恢复继承全局。', 'ok', 'deviceConfigStatus');
    } catch (error) {
      if (error.status === 401) {
        this.closeDrawer(true);
        this.onError(error);
      } else {
        setStatus(error.message, 'err', 'deviceConfigStatus');
      }
    }
  }

  async toggleEnabled() {
    if (!this.current || !canWrite(this.getUser())) return;
    const device = this.current.device;
    const next = !device.enabled;
    const ok = await openConfirmModal({
      title: next ? '启用设备？' : '停用设备？',
      message: next
        ? `重新启用「${device.name}」（${device.device_id}），允许其继续接入。`
        : `停用「${device.name}」（${device.device_id}）后，该设备将无法连接或鉴权。`,
      confirmText: next ? '启用' : '停用',
      danger: !next,
    });
    if (!ok) return;
    try {
      const res = await this.api.updateDevice(device.id, { enabled: next });
      this.current.device = res.device;
      this._syncListItem(res.device);
      this.renderDrawer(this.current);
      this.renderList();
      toast(next ? '设备已启用。' : '设备已停用。');
    } catch (error) {
      if (error.status === 401) {
        this.closeDrawer(true);
        this.onError(error);
      } else {
        setStatus(error.message, 'err', 'deviceTokenStatus');
      }
    }
  }

  async regenerateToken(tokenCode, showBtn) {
    if (!this.current || !canWrite(this.getUser())) return;
    const device = this.current.device;
    const ok = await openConfirmModal({
      title: '重新生成设备 Token？',
      message: `重新生成后，「${device.name}」的旧 Token 将立即失效，需要更新设备端配置。`,
      confirmText: '重新生成',
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await this.api.regenerateDeviceToken(device.id);
      this.current.device = res.device;
      this._syncListItem(res.device);
      this.revealedToken = res.device.token || '';
      tokenCode.textContent = this.revealedToken || res.device.token_masked;
      if (showBtn) showBtn.textContent = '隐藏';
      setStatus('新 Token 已生成，旧 Token 已失效。', 'ok', 'deviceTokenStatus');
    } catch (error) {
      if (error.status === 401) {
        this.closeDrawer(true);
        this.onError(error);
      } else {
        setStatus(error.message, 'err', 'deviceTokenStatus');
      }
    }
  }

  async remove() {
    if (!this.current || !canWrite(this.getUser())) return;
    const device = this.current.device;
    const ok = await openConfirmModal({
      title: '删除设备',
      message: `确定永久删除设备「${device.name}」？其 Token 将立即失效，历史会话记录会保留。`,
      confirmText: '永久删除',
      danger: true,
      requireInput: device.device_id,
      inputLabel: `请输入设备 ID「${device.device_id}」以确认删除`,
    });
    if (!ok) return;
    try {
      await this.api.deleteDevice(device.id);
      this.closeDrawer(true);
      await this.load();
      toast('设备已删除。');
    } catch (error) {
      if (error.status === 401) {
        this.closeDrawer(true);
        this.onError(error);
      } else {
        setStatus(error.message, 'err', 'deviceTokenStatus');
      }
    }
  }

  _syncListItem(updated) {
    const idx = this.list.findIndex((item) => item.id === updated.id);
    if (idx >= 0) this.list[idx] = updated;
  }

  async _copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    document.execCommand('copy');
    area.remove();
  }
}
