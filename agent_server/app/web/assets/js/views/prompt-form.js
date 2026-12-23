import { $, badge, fillKv } from '../dom.js';
import { sortedUnique, TOOL_GROUPS, toolGroup, toolLabel } from '../format.js';

/**
 * Split prompt, tools, safety, behavior and VAD views.
 *
 * Each view owns its own draft state and submit payload so saving one tab
 * never overwrites or submits drafts from another panel.
 */
export class PromptForm {
  constructor() {
    // Roles
    this.stageSelect = $('stageSelect');
    this.stageList = $('stageList');
    this.stageTitle = $('stageTitle');
    this.stageDesc = $('stageDesc');
    this.stageStateTags = $('stageStateTags');
    this.stagePreview = $('stagePreview');
    this.stageMeta = $('stageMeta');
    this.stageApplyBtn = $('stageApplyBtn');
    this.rolesPolicyBadge = $('rolesPolicyBadge');

    // Safety
    this.safetyFullPrompt = $('safetyFullPrompt');
    this.safetyMetaKv = $('safetyMetaKv');

    // Tools
    this.toolsEnabled = $('toolsEnabled');
    this.toolRouting = $('toolRouting');
    this.toolsList = $('toolsList');
    this.toolsRegistryBadge = $('toolsRegistryBadge');
    this.toolsSummaryHint = $('toolsSummaryHint');
    this.toolsFilterHint = $('toolsFilterHint');
    this.toolsMissingNotice = $('toolsMissingNotice');
    this.toolSearch = $('toolSearch');
    this.toolsSaveBtn = $('toolsSaveBtn');

    // Behavior
    this.greeting = $('greeting');
    this.idleTimeout = $('idleTimeout');
    this.maxHistory = $('maxHistory');
    this.defaultCity = $('defaultCity');
    this.timezone = $('timezone');
    this.behaviorCurrentKv = $('behaviorCurrentKv');

    // VAD
    this.vadProvider = $('vadProvider');
    this.vadEnd = $('vadEnd');
    this.vadShortEnd = $('vadShortEnd');
    this.vadSlowEnd = $('vadSlowEnd');
    this.vadMinSpeech = $('vadMinSpeech');
    this.vadTextAssist = $('vadTextAssist');
    this.streamReply = $('streamReply');
    this.vadCurrentKv = $('vadCurrentKv');

    // State
    this.stages = [];
    this.activeStageId = '';
    this.previewStageId = '';
    this.policyVersion = '';
    this.promptEditable = false;

    this.tools = [];
    this.toolsRegistryReady = false;
    this.toolsConfigured = false;
    this.toolsAvailable = false;
    this.disabledToolSet = new Set();
    this.canWrite = true;

    this.dirtyBehavior = false;
    this.dirtyVad = false;
    this.dirtyTools = false;

    this._wire();
  }

  _wire() {
    this.stageSelect.addEventListener('change', () => {
      this.previewStageId = this.stageSelect.value;
      this.renderRoles();
    });

    for (const el of [
      this.greeting,
      this.idleTimeout,
      this.maxHistory,
      this.defaultCity,
      this.timezone,
    ]) {
      el.addEventListener('input', () => { this.dirtyBehavior = true; });
    }

    for (const el of [
      this.vadProvider,
      this.vadEnd,
      this.vadShortEnd,
      this.vadSlowEnd,
      this.vadMinSpeech,
      this.vadTextAssist,
      this.streamReply,
    ]) {
      el.addEventListener('input', () => { this.dirtyVad = true; });
      el.addEventListener('change', () => { this.dirtyVad = true; });
    }

    this.toolsEnabled.addEventListener('change', () => {
      this.dirtyTools = true;
      this.updateToolsSummary();
    });
    this.toolRouting.addEventListener('change', () => {
      this.dirtyTools = true;
    });
    this.toolSearch.addEventListener('input', () => {
      this.renderToolsList();
    });
  }

  render(data, { canWrite = true } = {}) {
    this.canWrite = canWrite;
    const settings = data.settings || {};

    this.stages = data.stages || data.presets || [];
    this.activeStageId = settings.stage_id || (this.stages[0]?.id ?? '');
    if (!this.previewStageId || !this.stages.some((s) => s.id === this.previewStageId)) {
      this.previewStageId = this.activeStageId;
    }
    this.policyVersion = data.prompt_policy_version || this.stages[0]?.policy_version || '—';
    this.promptEditable = Boolean(data.prompt_editable);

    this.renderRoles();
    this.renderSafety();
    this.renderBehavior(settings, canWrite);
    this.renderVad(settings, canWrite);
    this.renderTools(data, canWrite);
  }

  renderRoles() {
    this.rolesPolicyBadge.textContent = `策略版本 ${this.policyVersion}`;

    this.stageSelect.replaceChildren();
    for (const stage of this.stages) {
      const opt = document.createElement('option');
      opt.value = stage.id;
      opt.textContent = stage.name + (stage.id === this.activeStageId ? '（当前生效）' : '');
      this.stageSelect.appendChild(opt);
    }
    this.stageSelect.value = this.previewStageId;

    this.stageList.replaceChildren();
    for (const stage of this.stages) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'pick-item' + (stage.id === this.previewStageId ? ' picked' : '');
      btn.setAttribute('aria-pressed', String(stage.id === this.previewStageId));

      const left = document.createElement('span');
      const strong = document.createElement('strong');
      strong.textContent = stage.name;
      const small = document.createElement('small');
      small.className = 'mono';
      small.textContent = stage.id;
      left.append(strong, small);

      const right = stage.id === this.activeStageId
        ? badge('全局生效', 'ok')
        : (() => {
            const arrow = document.createElement('span');
            arrow.className = 'hint';
            arrow.textContent = '预览';
            return arrow;
          })();

      btn.append(left, right);
      btn.addEventListener('click', () => {
        this.previewStageId = stage.id;
        this.renderRoles();
      });
      this.stageList.appendChild(btn);
    }

    const preview = this.selectedStage();
    this.stageTitle.textContent = preview ? preview.name : '请选择模板';
    this.stageDesc.textContent = preview ? preview.description : '';
    this.stagePreview.textContent = preview ? preview.prompt : '';

    this.stageStateTags.replaceChildren();
    if (preview) {
      if (preview.id === this.activeStageId) {
        this.stageStateTags.appendChild(badge('全局生效', 'ok'));
      } else {
        this.stageStateTags.appendChild(badge('正在预览', 'warn'));
      }
      this.stageStateTags.appendChild(badge('只读', 'neutral'));
      this.stageMeta.textContent =
        `模板 ID：${preview.id} · 策略版本：${preview.policy_version || this.policyVersion} · ${preview.chars} 字`;
    } else {
      this.stageMeta.textContent = '';
    }

    const isSame = Boolean(preview && preview.id === this.activeStageId);
    this.stageApplyBtn.disabled = !preview || isSame || !this.canWrite;
    this.stageApplyBtn.textContent = isSame ? '当前全局模板' : '应用到全局';
  }

  selectedStage() {
    return this.stages.find((stage) => stage.id === this.previewStageId) || null;
  }

  activeStage() {
    return this.stages.find((stage) => stage.id === this.activeStageId) || null;
  }

  renderSafety() {
    const active = this.activeStage();
    this.safetyFullPrompt.textContent = active ? active.prompt : '未加载到生效模板。';
    fillKv(this.safetyMetaKv, [
      ['策略版本', this.policyVersion],
      ['自由提示词', this.promptEditable ? badge('可编辑', 'warn') : badge('已禁用', 'ok')],
      ['适用模板', `${this.stages.length} 套审核模板共用护栏`],
      ['当前全局角色', active ? `${active.name} (${active.id})` : '—'],
    ]);
  }

  renderBehavior(settings, canWrite = true) {
    this.greeting.value = settings.greeting_text || '';
    this.idleTimeout.value = String(settings.idle_timeout_s ?? 30);
    this.maxHistory.value = String(settings.max_history ?? 12);
    this.defaultCity.value = settings.default_city || '';
    this.timezone.value = settings.timezone || '';

    for (const el of [
      this.greeting,
      this.idleTimeout,
      this.maxHistory,
      this.defaultCity,
      this.timezone,
    ]) {
      el.disabled = !canWrite;
    }

    fillKv(this.behaviorCurrentKv, [
      ['欢迎语', settings.greeting_text || '（不播放）'],
      ['空闲结束', settings.idle_timeout_s ? `${settings.idle_timeout_s} 秒` : '不自动结束'],
      ['历史轮数', `${settings.max_history ?? '—'} 轮`],
      ['默认城市', settings.default_city || '—'],
      ['时区', settings.timezone || '—'],
    ]);
    this.dirtyBehavior = false;
  }

  readBehavior() {
    return {
      greeting_text: this.greeting.value.trim(),
      idle_timeout_s: Number(this.idleTimeout.value),
      max_history: Number(this.maxHistory.value),
      default_city: this.defaultCity.value.trim(),
      timezone: this.timezone.value.trim(),
    };
  }

  renderVad(settings, canWrite = true) {
    const mode = String(settings.vad_provider || 'adaptive');
    // Preserve any server-returned mode not in the default option list so opening
    // the page never silently rewrites an unrecognized mode.
    const known = new Set([...this.vadProvider.options].map((opt) => opt.value));
    if (mode && !known.has(mode)) {
      const custom = document.createElement('option');
      custom.value = mode;
      custom.textContent = `${mode} · 当前服务端值`;
      this.vadProvider.appendChild(custom);
    }
    this.vadProvider.value = mode;
    this.vadEnd.value = String(settings.vad_end_ms ?? 300);
    this.vadShortEnd.value = String(settings.vad_short_end_ms ?? 220);
    this.vadSlowEnd.value = String(settings.vad_slow_end_ms ?? 760);
    this.vadMinSpeech.value = String(settings.vad_min_speech_ms ?? 160);
    this.vadTextAssist.checked = Boolean(settings.vad_text_assist);
    this.streamReply.checked = Boolean(settings.stream_reply);

    for (const el of [
      this.vadProvider,
      this.vadEnd,
      this.vadShortEnd,
      this.vadSlowEnd,
      this.vadMinSpeech,
      this.vadTextAssist,
      this.streamReply,
    ]) {
      el.disabled = !canWrite;
    }

    fillKv(this.vadCurrentKv, [
      ['检测模式', mode],
      ['短词收尾', `${settings.vad_short_end_ms ?? 220} ms`],
      ['普通句收尾', `${settings.vad_end_ms ?? 300} ms`],
      ['未完句保护', `${settings.vad_slow_end_ms ?? 760} ms`],
      ['有效人声下限', `${settings.vad_min_speech_ms ?? 160} ms`],
      ['中间文字辅助', settings.vad_text_assist ? '开启' : '关闭'],
      ['首句流式播放', settings.stream_reply ? '开启' : '关闭'],
    ]);
    this.dirtyVad = false;
  }

  readVad() {
    return {
      vad_provider: this.vadProvider.value,
      vad_end_ms: Number(this.vadEnd.value),
      vad_short_end_ms: Number(this.vadShortEnd.value),
      vad_slow_end_ms: Number(this.vadSlowEnd.value),
      vad_min_speech_ms: Number(this.vadMinSpeech.value),
      vad_text_assist: this.vadTextAssist.checked,
      stream_reply: this.streamReply.checked,
    };
  }

  renderTools(data, canWrite = true) {
    const settings = data.settings || {};
    this.tools = data.tools || [];
    this.toolsRegistryReady = Object.hasOwn(data, 'tools_registry_ready')
      ? Boolean(data.tools_registry_ready)
      : this.tools.length > 0 || Boolean(data.tools_available);
    this.toolsConfigured = Object.hasOwn(data, 'tools_configured')
      ? Boolean(data.tools_configured)
      : Boolean(settings.tools_enabled);
    this.toolsAvailable = Boolean(data.tools_available);

    this.disabledToolSet = new Set(sortedUnique(settings.disabled_tools || []));
    this.toolsEnabled.checked = Boolean(settings.tools_enabled);
    this.toolRouting.checked = Boolean(settings.tool_routing);
    this.toolsEnabled.disabled = !canWrite;
    this.toolRouting.disabled = !canWrite;

    this.toolsRegistryBadge.textContent = this.toolsRegistryReady
      ? this.toolsAvailable
        ? '注册表已就绪 · 可用'
        : '注册表已就绪 · 已停用'
      : '注册表未就绪';
    this.toolsRegistryBadge.className = 'tag ' + (this.toolsAvailable ? 'on' : '');

    if (!this.toolsRegistryReady) {
      this.toolsMissingNotice.hidden = false;
      this.toolsMissingNotice.textContent =
        '服务端启动时未初始化工具注册表（例如 MOCK_PIPELINE=1 或 AGENT_TOOLS=0）。' +
        '为防止误删已保存的禁用名单，当前禁止用空目录清空 disabled_tools。';
    } else if (this.tools.length === 0) {
      this.toolsMissingNotice.hidden = false;
      this.toolsMissingNotice.textContent = '工具注册表已创建，但当前没有任何已注册工具。';
    } else {
      this.toolsMissingNotice.hidden = true;
    }

    this.toolsSaveBtn.disabled = !canWrite;
    this.renderToolsList();
    this.dirtyTools = false;
  }

  renderToolsList() {
    this.toolsList.replaceChildren();
    const query = this.toolSearch.value.trim().toLowerCase();

    if (!this.tools.length) {
      const empty = document.createElement('p');
      empty.className = 'hint';
      empty.textContent = this.toolsRegistryReady
        ? '没有已注册工具。'
        : '未注册工具，已有禁用清单已受保护保留。';
      this.toolsList.appendChild(empty);
      this.updateToolsSummary();
      return;
    }

    const filtered = this.tools.filter((tool) => {
      if (!query) return true;
      return (
        tool.name.toLowerCase().includes(query) ||
        toolLabel(tool.name).toLowerCase().includes(query) ||
        String(tool.description || '').toLowerCase().includes(query)
      );
    });

    if (!filtered.length) {
      const empty = document.createElement('p');
      empty.className = 'hint';
      empty.textContent = '没有匹配筛选条件的工具。';
      this.toolsList.appendChild(empty);
      this.updateToolsSummary();
      return;
    }

    const grouped = new Map();
    for (const tool of filtered) {
      const gid = toolGroup(tool.name);
      if (!grouped.has(gid)) grouped.set(gid, []);
      grouped.get(gid).push(tool);
    }

    for (const group of TOOL_GROUPS) {
      const items = grouped.get(group.id);
      if (!items || !items.length) continue;

      const sec = document.createElement('div');
      sec.className = 'tool-group';
      const title = document.createElement('div');
      title.className = 'tool-group-title';
      title.textContent = group.title;

      const grid = document.createElement('div');
      grid.className = 'tool-grid';

      for (const tool of items) {
        const label = document.createElement('label');
        label.className = 'tool-item';

        const meta = document.createElement('span');
        meta.className = 'tool-item-meta';
        const strong = document.createElement('strong');
        strong.textContent = toolLabel(tool.name);
        const code = document.createElement('code');
        code.textContent = tool.name;
        const desc = document.createElement('small');
        desc.textContent = tool.description || '';
        meta.append(strong, code, desc);

        const sw = document.createElement('input');
        sw.type = 'checkbox';
        sw.className = 'switch';
        sw.value = tool.name;
        sw.disabled = !this.canWrite;
        sw.checked = !this.disabledToolSet.has(tool.name);
        sw.addEventListener('change', () => {
          if (sw.checked) this.disabledToolSet.delete(tool.name);
          else this.disabledToolSet.add(tool.name);
          this.dirtyTools = true;
          this.updateToolsSummary();
        });

        label.append(meta, sw);
        grid.appendChild(label);
      }

      sec.append(title, grid);
      this.toolsList.appendChild(sec);
    }

    this.toolsFilterHint.textContent = query
      ? `当前筛选匹配 ${filtered.length} / ${this.tools.length} 项；全选/全不选仅作用于当前可见项。`
      : '硬件音量/设备控制单独受设备策略与回执约束。';
    this.updateToolsSummary();
  }

  setVisibleTools(checked) {
    if (!this.canWrite || !this.toolsRegistryReady) return;
    const boxes = this.toolsList.querySelectorAll('input[type="checkbox"]');
    for (const box of boxes) {
      box.checked = checked;
      if (checked) this.disabledToolSet.delete(box.value);
      else this.disabledToolSet.add(box.value);
    }
    this.dirtyTools = true;
    this.updateToolsSummary();
  }

  updateToolsSummary() {
    const total = this.tools.length;
    const enabledCount = this.tools.filter((t) => !this.disabledToolSet.has(t.name)).length;
    const extraDisabled = [...this.disabledToolSet].filter(
      (name) => !this.tools.some((t) => t.name === name),
    );
    const parts = [
      `已预选 ${enabledCount} / ${total} 项`,
      this.toolsEnabled.checked
        ? enabledCount > 0
          ? '总开关已开启'
          : '未选择任何可调用工具'
        : '总开关已关闭（保留已选项目）',
      `配置开关：${this.toolsConfigured ? '开启' : '关闭'}`,
      `实际可用：${this.toolsAvailable ? '是' : '否'}`,
    ];
    if (extraDisabled.length) {
      parts.push(`另保留 ${extraDisabled.length} 个当前目录外禁用项`);
    }
    this.toolsSummaryHint.textContent = parts.join(' · ');
  }

  readTools() {
    // Always preserve disabled tool names that are not in the current catalog.
    return {
      tools_enabled: this.toolsEnabled.checked,
      tool_routing: this.toolRouting.checked,
      disabled_tools: sortedUnique([...this.disabledToolSet]),
    };
  }
}
