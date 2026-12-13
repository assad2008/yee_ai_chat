import { $ } from '../dom.js';

/** System-prompt presets, per-tool toggles and conversation behavior. */
export class PromptForm {
  constructor() {
    this.presetSelect = $('promptPreset');
    this.presetDesc = $('presetDesc');
    this.presetPreview = $('presetPreview');
    this.presetApplyBtn = $('presetApplyBtn');
    this.presetDeleteBtn = $('presetDeleteBtn');
    this.presetName = $('presetName');
    this.presetSaveBtn = $('presetSaveBtn');

    this.promptInput = $('prompt');
    this.promptCount = $('promptCount');
    this.toolsList = $('toolsList');
    this.toolsHint = $('toolsHint');
    this.toolsEnabled = $('toolsEnabled');
    this.toolsAllBtn = $('toolsAllBtn');
    this.toolsNoneBtn = $('toolsNoneBtn');

    this.greeting = $('greeting');
    this.idleTimeout = $('idleTimeout');
    this.maxHistory = $('maxHistory');
    this.defaultCity = $('defaultCity');
    this.timezone = $('timezone');
    this.vadProvider = $('vadProvider');
    this.vadEnd = $('vadEnd');
    this.vadShortEnd = $('vadShortEnd');
    this.vadSlowEnd = $('vadSlowEnd');
    this.vadMinSpeech = $('vadMinSpeech');
    this.vadTextAssist = $('vadTextAssist');
    this.streamReply = $('streamReply');
    this.toolRouting = $('toolRouting');

    this.presets = [];
    this.tools = [];
    this.toolsAvailable = false;

    this.promptInput.addEventListener('input', () => {
      this.updatePromptCount();
      this.syncPresetSelection();
    });
    this.presetSelect.addEventListener('change', () => this.updatePresetMeta());
  }

  render(data) {
    const settings = data.settings;
    this.presets = data.presets || [];
    this.tools = data.tools || [];
    this.toolsAvailable = Boolean(data.tools_available);

    this.promptInput.value = settings.system_prompt || '';
    this.greeting.value = settings.greeting_text || '';
    this.idleTimeout.value = String(settings.idle_timeout_s ?? 30);
    this.maxHistory.value = String(settings.max_history ?? 12);
    this.defaultCity.value = settings.default_city || '';
    this.timezone.value = settings.timezone || '';
    this.vadProvider.value = ['adaptive', 'webrtcvad', 'energy'].includes(
      settings.vad_provider,
    )
      ? settings.vad_provider
      : 'adaptive';
    this.vadEnd.value = String(settings.vad_end_ms ?? 400);
    this.vadShortEnd.value = String(settings.vad_short_end_ms ?? 300);
    this.vadSlowEnd.value = String(settings.vad_slow_end_ms ?? 760);
    this.vadMinSpeech.value = String(settings.vad_min_speech_ms ?? 160);
    this.vadTextAssist.checked = Boolean(settings.vad_text_assist);
    this.streamReply.checked = Boolean(settings.stream_reply);
    this.toolRouting.checked = Boolean(settings.tool_routing);
    this.toolsEnabled.checked = Boolean(settings.tools_enabled);

    this.updatePromptCount();
    this.setPresets(this.presets);
    this.renderTools(settings.disabled_tools || []);
  }

  setPresets(presets, selectId = '') {
    this.presets = presets || [];
    this.presetSelect.innerHTML = '';

    const custom = document.createElement('option');
    custom.value = '';
    custom.textContent = '自定义 / 当前提示词';
    this.presetSelect.appendChild(custom);

    for (const preset of this.presets) {
      const option = document.createElement('option');
      option.value = preset.id;
      option.textContent = preset.name + (preset.builtin ? '' : '（自定义）');
      this.presetSelect.appendChild(option);
    }

    if (selectId !== undefined && selectId !== null && selectId !== '') {
      this.presetSelect.value = selectId;
    } else {
      this.syncPresetSelection();
    }
    this.updatePresetMeta();
  }

  selectedPreset() {
    const id = this.presetSelect.value;
    return this.presets.find((preset) => preset.id === id) || null;
  }

  selectedCustomId() {
    const preset = this.selectedPreset();
    return preset && !preset.builtin ? preset.id : '';
  }

  applyPreset(preset) {
    if (!preset) return;
    this.promptInput.value = preset.prompt;
    this.updatePromptCount();
    this.syncPresetSelection();
    this.updatePresetMeta();
  }

  applySelected() {
    this.applyPreset(this.selectedPreset());
  }

  syncPresetSelection() {
    const text = this.promptInput.value.trim();
    const match = this.presets.find((preset) => preset.prompt.trim() === text);
    this.presetSelect.value = match ? match.id : '';
    this.updatePresetMeta();
  }

  updatePresetMeta() {
    const preset = this.selectedPreset();
    this.presetApplyBtn.disabled = !preset;
    this.presetDeleteBtn.hidden = !preset || Boolean(preset.builtin);
    this.presetDesc.textContent = preset
      ? preset.description + (preset.builtin ? '' : ' · 自定义模板')
      : '当前提示词未匹配模板，可以输入名称保存为新模板。';
    this.presetPreview.hidden = !preset;
    this.presetPreview.textContent = preset ? preset.prompt : '';
  }

  updatePromptCount() {
    this.promptCount.textContent = String(this.promptInput.value.length);
  }

  renderTools(disabledTools) {
    const disabled = new Set(disabledTools || []);
    this.toolsList.innerHTML = '';

    if (!this.tools.length) {
      this.toolsHint.textContent = this.toolsAvailable
        ? '当前没有注册工具。'
        : '服务启动时未注册工具（AGENT_TOOLS=0 或 mock 模式），重启服务后可用。';
      return;
    }

    for (const tool of this.tools) {
      const label = document.createElement('label');
      label.className = 'tool-item';

      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = tool.name;
      checkbox.checked = !disabled.has(tool.name);
      checkbox.addEventListener('change', () => this.updateToolsHint());

      const text = document.createElement('span');
      const name = document.createElement('strong');
      name.textContent = tool.name;
      const description = document.createElement('small');
      description.textContent = tool.description;
      text.append(name, description);

      label.append(checkbox, text);
      this.toolsList.appendChild(label);
    }
    this.updateToolsHint();
  }

  setAllTools(checked) {
    for (const checkbox of this.toolsList.querySelectorAll(
      'input[type="checkbox"]',
    )) {
      checkbox.checked = checked;
    }
    this.updateToolsHint();
  }

  updateToolsHint() {
    const boxes = this.toolsList.querySelectorAll('input[type="checkbox"]');
    if (!boxes.length) return;
    const enabled = [...boxes].filter((box) => box.checked).length;
    this.toolsHint.textContent =
      `${enabled} / ${boxes.length} 个工具已启用` +
      (this.toolsAvailable ? '' : '；工具注册表未启用，重启后生效');
  }

  read() {
    const disabledTools = [];
    for (const checkbox of this.toolsList.querySelectorAll(
      'input[type="checkbox"]',
    )) {
      if (!checkbox.checked) disabledTools.push(checkbox.value);
    }
    return {
      system_prompt: this.promptInput.value.trim(),
      tools_enabled: this.toolsEnabled.checked,
      disabled_tools: disabledTools,
      greeting_text: this.greeting.value.trim(),
      idle_timeout_s: Number(this.idleTimeout.value),
      max_history: Number(this.maxHistory.value),
      default_city: this.defaultCity.value.trim(),
      timezone: this.timezone.value.trim(),
      vad_provider: this.vadProvider.value,
      vad_end_ms: Number(this.vadEnd.value),
      vad_short_end_ms: Number(this.vadShortEnd.value),
      vad_slow_end_ms: Number(this.vadSlowEnd.value),
      vad_min_speech_ms: Number(this.vadMinSpeech.value),
      vad_text_assist: this.vadTextAssist.checked,
      stream_reply: this.streamReply.checked,
      tool_routing: this.toolRouting.checked,
    };
  }
}
