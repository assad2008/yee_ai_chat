import { $ } from '../dom.js';

/**
 * Read-only role template selection plus tool and conversation behaviour.
 *
 * The six reviewed templates share one safety body and cannot be edited from
 * the browser.  The panel only chooses which reviewed template is active and
 * keeps everything that is safe to customise (tools, greeting, VAD).
 */
export class PromptForm {
  constructor() {
    this.stageSelect = $('stageSelect');
    this.stageDesc = $('stageDesc');
    this.stagePreview = $('stagePreview');
    this.stageMeta = $('stageMeta');
    this.stageApplyBtn = $('stageApplyBtn');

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

    this.stages = [];
    this.tools = [];
    this.toolsAvailable = false;

    this.stageSelect.addEventListener('change', () => this.updateStageMeta());
  }

  render(data) {
    const settings = data.settings;
    this.stages = data.stages || data.presets || [];
    this.tools = data.tools || [];
    this.toolsAvailable = Boolean(data.tools_available);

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
    this.vadEnd.value = String(settings.vad_end_ms ?? 300);
    this.vadShortEnd.value = String(settings.vad_short_end_ms ?? 220);
    this.vadSlowEnd.value = String(settings.vad_slow_end_ms ?? 760);
    this.vadMinSpeech.value = String(settings.vad_min_speech_ms ?? 160);
    this.vadTextAssist.checked = Boolean(settings.vad_text_assist);
    this.streamReply.checked = Boolean(settings.stream_reply);
    this.toolRouting.checked = Boolean(settings.tool_routing);
    this.toolsEnabled.checked = Boolean(settings.tools_enabled);

    this.setStages(settings.stage_id);
    this.renderTools(settings.disabled_tools || []);
  }

  setStages(selected) {
    this.stageSelect.innerHTML = '';
    for (const stage of this.stages) {
      const option = document.createElement('option');
      option.value = stage.id;
      option.textContent = stage.name;
      this.stageSelect.appendChild(option);
    }
    if (selected) this.stageSelect.value = selected;
    if (!this.stageSelect.value && this.stages.length) {
      this.stageSelect.value = this.stages[0].id;
    }
    this.updateStageMeta();
  }

  selectedStage() {
    const id = this.stageSelect.value;
    return this.stages.find((stage) => stage.id === id) || null;
  }

  updateStageMeta() {
    const stage = this.selectedStage();
    this.stageDesc.textContent = stage ? stage.description : '请选择一个角色模板。';
    this.stagePreview.textContent = stage ? stage.prompt : '';
    this.stageMeta.textContent = stage
      ? `模板 ${stage.id} · 策略版本 ${stage.policy_version} · ${stage.chars} 字 · ` +
        '公共护栏与角色正文各一份，只读。'
      : '';
    this.stageApplyBtn.disabled = !stage;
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
      stage_id: this.stageSelect.value,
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
