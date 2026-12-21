import { $, setStatus } from '../dom.js';
import { formatDateTime, rateHint } from '../format.js';

/** Device list, per-device token and per-device AI configuration. */
export class DeviceView {
  constructor(api, onError) {
    this.api = api;
    this.onError = onError;

    this.list = [];
    this.current = null;
    this.requestSeq = 0;

    this.voiceSelect = $('deviceVoice');
    this.voiceDesc = $('deviceVoiceDesc');
    this.rateInput = $('deviceRate');
    this.rateValue = $('deviceRateVal');
    this.rateHint = $('deviceRateHint');
    this.volumeInput = $('deviceVolume');
    this.volumeValue = $('deviceVolumeVal');
    this.pitchInput = $('devicePitch');
    this.pitchValue = $('devicePitchVal');
    this.stageSelect = $('deviceStage');
    this.stageDesc = $('deviceStageDesc');
    this.greeting = $('deviceGreeting');
    this.idle = $('deviceIdle');
    this.history = $('deviceHistory');
    this.city = $('deviceCity');
    this.timezone = $('deviceTimezone');
    this.model = $('deviceModel');
    this.temperature = $('deviceTemperature');
    this.temperatureValue = $('deviceTemperatureVal');
    this.thinking = $('deviceThinking');
    this.toolsEnabled = $('deviceToolsEnabled');
    this.toolsList = $('deviceToolsList');
    this.toolsHint = $('deviceToolsHint');

    this.tokenCard = $('deviceTokenCard');
    this.tokenValue = $('deviceTokenValue');
    this.token = '';
    this.tokenMasked = '';
    this.tokenVisible = false;
    this.configCard = $('deviceConfigCard');
    this.configTitle = $('deviceConfigTitle');
    this.configDesc = $('deviceConfigDesc');
    this.configMode = $('deviceConfigMode');
    this.toggleBtn = $('deviceToggleBtn');

    this.stagesById = new Map();
    this.voicesById = new Map();
    this.tools = [];

    this.voiceSelect.addEventListener('change', () => this.updateVoiceDesc());
    this.rateInput.addEventListener('input', () => this.updateRate());
    this.volumeInput.addEventListener('input', () => this.updateVolume());
    this.pitchInput.addEventListener('input', () => this.updatePitch());
    this.temperature.addEventListener('input', () => this.updateTemperature());
    this.stageSelect.addEventListener('change', () => this.updateStageDesc());

    $('deviceAddBtn').addEventListener('click', () => this.showCreateBox());
    $('deviceCreateCancel').addEventListener('click', () => this.hideCreateBox());
    $('deviceCreateBtn').addEventListener('click', () => this.create());
    $('deviceTokenShow').addEventListener('click', () => this.toggleToken());
    $('deviceTokenCopy').addEventListener('click', () => this.copyToken());
    $('deviceTokenRegen').addEventListener('click', () => this.regenerateToken());
    $('deviceSaveBtn').addEventListener('click', () => this.save());
    $('deviceResetBtn').addEventListener('click', () => this.resetConfig());
    $('deviceReloadBtn').addEventListener('click', () => {
      if (this.current) this.select(this.current.device.id);
    });
    $('deviceToggleBtn').addEventListener('click', () => this.toggleEnabled());
    $('deviceDeleteBtn').addEventListener('click', () => this.remove());
  }

  async load() {
    try {
      const data = await this.api.devices();
      this.list = data.devices || [];
      this.renderList();
    } catch (error) {
      this.onError(error);
    }
  }

  updatePresence({ seen, total, online }) {
    if (total !== this.list.length) return this.load();
    for (const device of this.list) {
      const row = $('deviceRows').querySelector('tr[data-device-id="' + device.id + '"]');
      if (!row) continue;
      const active = Object.hasOwn(seen, device.id);
      if (active) device.last_seen_at = seen[device.id];
      device.online = active;
      row.cells[3].replaceChildren(
        device.enabled ? this.badge('已启用', 'ok') : this.badge('已停用', 'err'),
      );
      if (active) row.cells[3].append(' ', this.badge('在线', 'ok'));
      row.cells[4].textContent = formatDateTime(device.last_seen_at);
    }
    $('deviceListHint').textContent =
      '共 ' + total + ' 台设备 · 在线 ' + online + ' 台 · 每 5 秒更新，65 秒未报到且无会话视为离线。';
  }

  renderList() {
    const tbody = $('deviceRows');
    tbody.innerHTML = '';

    if (!this.list.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 7;
      cell.className = 'empty';
      cell.textContent = '还没有设备。点击“添加设备”生成专属 Token。';
      row.appendChild(cell);
      tbody.appendChild(row);
    } else {
      for (const device of this.list) {
        const row = document.createElement('tr');

        const nameCell = document.createElement('td');
        const nameBox = document.createElement('div');
        nameBox.className = 'device-name';
        const strong = document.createElement('strong');
        strong.textContent = device.name;
        const small = document.createElement('small');
        small.textContent = device.device_id;
        nameBox.append(strong, small);
        nameCell.appendChild(nameBox);
        row.appendChild(nameCell);

        this.cell(row, device.firmware_version || '—');

        const tokenCell = document.createElement('td');
        const token = document.createElement('code');
        token.textContent = device.token_masked || '—';
        tokenCell.appendChild(token);
        row.appendChild(tokenCell);

        const statusCell = document.createElement('td');
        statusCell.append(
          device.enabled ? this.badge('已启用', 'ok') : this.badge('已停用', 'err'),
        );
        row.dataset.deviceId = String(device.id);
        if (device.online) {
          statusCell.append(document.createTextNode(' '));
          statusCell.append(this.badge('在线', 'ok'));
        }
        row.appendChild(statusCell);

        this.cell(row, formatDateTime(device.last_seen_at));

        const configCell = document.createElement('td');
        const overrideCount = Number(device.override_count || 0);
        configCell.textContent = overrideCount
          ? `${overrideCount} 项独立`
          : '继承全局';
        row.appendChild(configCell);

        const actionCell = document.createElement('td');
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'ghost small';
        button.textContent = '管理';
        button.addEventListener('click', () => this.select(device.id));
        actionCell.appendChild(button);
        row.appendChild(actionCell);

        tbody.appendChild(row);
      }
    }

    const online = this.list.filter((device) => device.online).length;
    $('deviceListHint').textContent = `共 ${this.list.length} 台设备 · 在线 ${online} 台。` +
      ' 每台设备只能使用自己的 Token 接入。';
  }

  badge(text, kind) {
    const element = document.createElement('span');
    element.className = 'badge ' + kind;
    element.textContent = text;
    return element;
  }

  cell(row, value) {
    const cell = document.createElement('td');
    cell.textContent = value === undefined || value === null || value === ''
      ? '—'
      : String(value);
    row.appendChild(cell);
  }

  async select(deviceId) {
    const seq = ++this.requestSeq;
    try {
      const data = await this.api.device(deviceId);
      if (seq !== this.requestSeq) return;
      this.renderDetail(data);
    } catch (error) {
      if (seq !== this.requestSeq) return;
      this.onError(error);
    }
  }

  renderDetail(data) {
    this.current = data;
    const device = data.device;
    this.voicesById = new Map((data.voices || []).map((voice) => [voice.id, voice]));
    this.stagesById = new Map(
      (data.stages || data.presets || []).map((stage) => [stage.id, stage]),
    );
    this.tools = data.tools || [];

    this.configCard.hidden = false;
    this.tokenCard.hidden = false;
    this.setToken(device);
    setStatus('', '', 'deviceTokenStatus');

    this.configTitle.textContent = `设备配置 · ${device.name}`;
    this.configDesc.textContent =
      `设备 ID：${device.device_id} · 固件版本：${device.firmware_version || '—'} · 上次连接：` +
      formatDateTime(device.last_connected_at);
    const overrides = Number(device.override_count || 0);
    this.configMode.textContent = overrides
      ? `独立配置 ${overrides} 项`
      : '继承全局配置';
    this.toggleBtn.textContent = device.enabled ? '停用设备' : '启用设备';

    const settings = device.effective || {};
    this.fillVoices(settings.voice);
    this.rateInput.value = String(settings.speech_rate ?? 0);
    this.volumeInput.value = String(settings.volume ?? 50);
    this.pitchInput.value = String(settings.nls_tts_pitch ?? 0);
    this.fillStages(settings.stage_id);
    this.greeting.value = settings.greeting_text || '';
    this.idle.value = String(settings.idle_timeout_s ?? 30);
    this.history.value = String(settings.max_history ?? 12);
    this.city.value = settings.default_city || '';
    this.timezone.value = settings.timezone || '';
    this.model.value = settings.llm_model || '';
    this.temperature.value = String(settings.llm_temperature ?? 0.7);
    this.thinking.checked = Boolean(settings.thinking);
    this.toolsEnabled.checked = Boolean(settings.tools_enabled);
    this.renderTools(settings.disabled_tools || []);

    this.updateRate();
    this.updateVolume();
    this.updatePitch();
    this.updateTemperature();
    setStatus('', '', 'deviceConfigStatus');
  }

  fillStages(selected) {
    this.stageSelect.innerHTML = '';
    const inherit = document.createElement('option');
    inherit.value = '';
    inherit.textContent = '继承全局角色模板';
    this.stageSelect.appendChild(inherit);
    for (const [id, stage] of this.stagesById) {
      const option = document.createElement('option');
      option.value = id;
      option.textContent = stage.name;
      this.stageSelect.appendChild(option);
    }
    this.stageSelect.value = selected || '';
    this.updateStageDesc();
  }

  updateStageDesc() {
    const stage = this.stagesById.get(this.stageSelect.value);
    this.stageDesc.textContent = stage
      ? `${stage.description} · 策略版本 ${stage.policy_version}`
      : '跟随全局角色模板；只保存本页其他字段时不会单独固定角色。';
  }

  fillVoices(selected) {
    this.voiceSelect.innerHTML = '';
    for (const [id, voice] of this.voicesById) {
      const option = document.createElement('option');
      option.value = id;
      option.textContent = voice.name + ' · ' + voice.desc;
      this.voiceSelect.appendChild(option);
    }
    this.voiceSelect.value = selected || [...this.voicesById.keys()][0] || '';
    this.updateVoiceDesc();
  }

  updateVoiceDesc() {
    const voice = this.voicesById.get(this.voiceSelect.value);
    this.voiceDesc.textContent = voice ? voice.desc : '';
  }

  updateRate() {
    const rate = Number(this.rateInput.value);
    this.rateValue.textContent = String(rate);
    this.rateHint.textContent = rateHint(rate);
  }

  updateVolume() {
    this.volumeValue.textContent = this.volumeInput.value;
  }

  updatePitch() {
    this.pitchValue.textContent = this.pitchInput.value;
  }

  updateTemperature() {
    this.temperatureValue.textContent = Number(this.temperature.value).toFixed(2);
  }

  renderTools(disabledTools) {
    const disabled = new Set(disabledTools || []);
    this.toolsList.innerHTML = '';
    if (!this.tools.length) {
      this.toolsHint.textContent = this.current && this.current.tools_available
        ? '当前没有注册工具。'
        : '服务端未注册工具（AGENT_TOOLS=0 或 mock 模式）。';
      return;
    }
    for (const tool of this.tools) {
      const label = document.createElement('label');
      label.className = 'tool-item';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = tool.name;
      checkbox.checked = !disabled.has(tool.name);
      const text = document.createElement('span');
      const name = document.createElement('strong');
      name.textContent = tool.name;
      const description = document.createElement('small');
      description.textContent = tool.description;
      text.append(name, description);
      label.append(checkbox, text);
      this.toolsList.appendChild(label);
    }
    this.toolsHint.textContent = `${this.tools.length} 个工具可选，未勾选的工具不会提供给这台设备。`;
  }

  readConfig() {
    const disabledTools = [];
    for (const checkbox of this.toolsList.querySelectorAll(
      'input[type="checkbox"]',
    )) {
      if (!checkbox.checked) disabledTools.push(checkbox.value);
    }
    return {
      voice: this.voiceSelect.value,
      speech_rate: Number(this.rateInput.value),
      volume: Number(this.volumeInput.value),
      nls_tts_pitch: Number(this.pitchInput.value),
      stage_id: this.stageSelect.value || null,
      greeting_text: this.greeting.value.trim(),
      idle_timeout_s: Number(this.idle.value),
      max_history: Number(this.history.value),
      default_city: this.city.value.trim(),
      timezone: this.timezone.value.trim(),
      llm_model: this.model.value.trim(),
      llm_temperature: Number(this.temperature.value),
      thinking: this.thinking.checked,
      tools_enabled: this.toolsEnabled.checked,
      disabled_tools: disabledTools,
    };
  }

  requireSelection() {
    if (!this.current) {
      setStatus('请先在设备列表里选择一台设备。', 'err', 'deviceConfigStatus');
      return false;
    }
    return true;
  }

  async save() {
    if (!this.requireSelection()) return;
    const payload = this.readConfig();
    if (!payload.llm_model) {
      setStatus('大模型名称不能为空。', 'err', 'deviceConfigStatus');
      return;
    }
    if (!payload.default_city || !payload.timezone) {
      setStatus('默认城市和时区不能为空。', 'err', 'deviceConfigStatus');
      return;
    }
    if (!Number.isFinite(payload.llm_temperature)) {
      setStatus('温度必须是数字。', 'err', 'deviceConfigStatus');
      return;
    }

    const button = $('deviceSaveBtn');
    button.disabled = true;
    setStatus('正在保存设备配置...', 'busy', 'deviceConfigStatus');
    try {
      await this.api.updateDeviceConfig(this.current.device.id, payload);
      await this.load();
      await this.select(this.current.device.id);
      setStatus('设备配置已保存，下一次对话生效。', 'ok', 'deviceConfigStatus');
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceConfigStatus');
    } finally {
      button.disabled = false;
    }
  }

  async resetConfig() {
    if (!this.requireSelection()) return;
    if (!confirm('让这台设备恢复继承全局 AI 配置？')) return;
    const button = $('deviceResetBtn');
    button.disabled = true;
    setStatus('正在恢复全局配置...', 'busy', 'deviceConfigStatus');
    try {
      await this.api.updateDeviceConfig(this.current.device.id, { reset: true });
      await this.load();
      await this.select(this.current.device.id);
      setStatus('已恢复继承全局配置。', 'ok', 'deviceConfigStatus');
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceConfigStatus');
    } finally {
      button.disabled = false;
    }
  }

  async toggleEnabled() {
    if (!this.requireSelection()) return;
    const device = this.current.device;
    const button = this.toggleBtn;
    button.disabled = true;
    try {
      await this.api.updateDevice(device.id, { enabled: !device.enabled });
      await this.load();
      await this.select(device.id);
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceConfigStatus');
    } finally {
      button.disabled = false;
    }
  }

  async regenerateToken() {
    if (!this.requireSelection()) return;
    if (!confirm('重新生成 Token？旧 Token 会立即失效，需要重新配置设备。')) return;
    const button = $('deviceTokenRegen');
    button.disabled = true;
    setStatus('正在生成新 Token...', 'busy', 'deviceTokenStatus');
    try {
      const data = await this.api.regenerateDeviceToken(this.current.device.id);
      this.current.device = data.device;
      this.setToken(data.device);
      await this.load();
      setStatus('新 Token 已生成，旧 Token 已失效。', 'ok', 'deviceTokenStatus');
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceTokenStatus');
    } finally {
      button.disabled = false;
    }
  }

  async remove() {
    if (!this.requireSelection()) return;
    const device = this.current.device;
    if (!confirm(`删除设备“${device.name}”？该设备的 Token 会立即失效，会话记录保留。`)) {
      return;
    }
    const button = $('deviceDeleteBtn');
    button.disabled = true;
    try {
      await this.api.deleteDevice(device.id);
      this.current = null;
      this.configCard.hidden = true;
      this.tokenCard.hidden = true;
      await this.load();
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceConfigStatus');
    } finally {
      button.disabled = false;
    }
  }

  showCreateBox() {
    $('deviceCreateBox').hidden = false;
    $('deviceName').focus();
    setStatus('', '', 'deviceCreateStatus');
  }

  hideCreateBox() {
    $('deviceCreateBox').hidden = true;
    $('deviceName').value = '';
    $('deviceId').value = '';
    setStatus('', '', 'deviceCreateStatus');
  }

  async create() {
    const name = $('deviceName').value.trim();
    if (!name) {
      setStatus('请输入设备名称。', 'err', 'deviceCreateStatus');
      return;
    }
    const payload = { name };
    const deviceId = $('deviceId').value.trim();
    if (deviceId) payload.device_id = deviceId;

    const button = $('deviceCreateBtn');
    button.disabled = true;
    setStatus('正在生成设备 Token...', 'busy', 'deviceCreateStatus');
    try {
      const data = await this.api.createDevice(payload);
      this.hideCreateBox();
      await this.load();
      await this.select(data.device.id);
      setStatus('设备已添加。请复制上方 Token 填到设备网页。', 'ok', 'deviceTokenStatus');
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'deviceCreateStatus');
    } finally {
      button.disabled = false;
    }
  }

  setToken(device, visible = false) {
    this.token = device.token || '';
    this.tokenMasked = device.token_masked || (this.token ? '••••••••' : '');
    this.tokenVisible = Boolean(visible && this.token);
    this.renderToken();
  }

  renderToken() {
    this.tokenValue.textContent = this.tokenVisible ? this.token : this.tokenMasked;
    const button = $('deviceTokenShow');
    button.textContent = this.tokenVisible ? '隐藏' : '显示';
    button.disabled = !this.token;
  }

  toggleToken() {
    if (!this.token) return;
    this.tokenVisible = !this.tokenVisible;
    this.renderToken();
  }

  async copyToken() {
    const text = this.token || '';
    if (!text) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = document.createElement('textarea');
        area.value = text;
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
      }
      setStatus('Token 已复制到剪贴板。', 'ok', 'deviceTokenStatus');
    } catch (_) {
      setStatus('复制失败，请手动选择 Token 文本。', 'err', 'deviceTokenStatus');
    }
  }
}
