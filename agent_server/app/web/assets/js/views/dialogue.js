import { $, badge, canWrite, fillKv, setStatus } from '../dom.js';
import { toolLabel } from '../format.js';

const EXAMPLES = [
  '二加四等于几？',
  '声音小一点',
  '我没说要调音量',
  '今天西安天气怎么样',
];

const DECISION_LABELS = {
  direct_tool: { label: '直连工具计划', kind: 'ok' },
  query_plan: { label: '只读查询计划', kind: 'ok' },
  device_plan: { label: '模拟设备控制', kind: 'warn' },
  model: { label: '待模型判断', kind: 'neutral' },
  clarify: { label: '需要澄清', kind: 'warn' },
  blocked: { label: '已阻断', kind: 'err' },
  safety_notice: { label: '安全提示', kind: 'warn' },
  chat: { label: '普通对话', kind: 'neutral' },
};

/** Isolated dry-run dialogue debugger (/admin/dialogue). */
export class DialogueView {
  constructor(api, onError, getUser) {
    this.api = api;
    this.onError = onError;
    this.getUser = getUser;

    this.roleSelect = $('dialogueRole');
    this.input = $('dialogueInput');
    this.runBtn = $('dialogueRunBtn');
    this.resultBox = $('dialogueResult');
    this.examplesWrap = $('dialogueExamples');
    this.sequenceFixture = $('dialogueSequenceFixture');
    this.sequenceInput = $('dialogueSequenceInput');
    this.sequenceRunBtn = $('dialogueSequenceRunBtn');
    this.sequenceStatus = $('dialogueSequenceStatus');
    this.sequenceResult = $('dialogueSequenceResult');

    this._renderExamples();
    this.runBtn.addEventListener('click', () => this.run());
    this.input.addEventListener('keydown', (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
        this.run();
      }
    });
    if (this.sequenceRunBtn) {
      this.sequenceRunBtn.addEventListener('click', () => this.runSequence());
    }
  }

  _renderExamples() {
    this.examplesWrap.replaceChildren();
    for (const sample of EXAMPLES) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ghost small';
      btn.textContent = sample;
      btn.addEventListener('click', () => {
        this.input.value = sample;
        this.input.focus();
      });
      this.examplesWrap.appendChild(btn);
    }
  }

  syncRoles(stages, activeStageId) {
    if (!stages || !stages.length) return;
    const prev = this.roleSelect.value;
    this.roleSelect.replaceChildren();
    for (const st of stages) {
      const opt = document.createElement('option');
      opt.value = st.id;
      opt.textContent = st.name;
      this.roleSelect.appendChild(opt);
    }
    this.roleSelect.value = prev && stages.some((s) => s.id === prev)
      ? prev
      : activeStageId || stages[0].id;
  }

  renderDisabled(message = '服务端未开启对话调试预演（DIALOGUE_PREVIEW_ENABLED=0）。') {
    this.runBtn.disabled = true;
    if (this.sequenceRunBtn) this.sequenceRunBtn.disabled = true;
    this.resultBox.replaceChildren();
    setStatus(message, 'err', 'dialogueStatus');
  }

  renderIdle() {
    const writer = canWrite(this.getUser());
    this.runBtn.disabled = !writer;
    if (this.sequenceRunBtn) this.sequenceRunBtn.disabled = !writer;
    if (!writer) {
      setStatus('只读账号无法执行对话预演。', '', 'dialogueStatus');
    } else {
      setStatus('', '', 'dialogueStatus');
    }
  }

  async run() {
    if (!canWrite(this.getUser())) return;
    const text = this.input.value.trim();
    if (!text) {
      setStatus('请输入模拟识别文本。', 'err', 'dialogueStatus');
      this.input.focus();
      return;
    }

    this.runBtn.disabled = true;
    setStatus('正在执行隔离预演...', 'busy', 'dialogueStatus');
    try {
      const data = await this.api.dialoguePreview({
        dry_run: true,
        text,
        stage_id: this.roleSelect.value || undefined,
      });
      this.renderResult(data);
      setStatus('预演完成，未产生任何真实副作用。', 'ok', 'dialogueStatus');
    } catch (error) {
      if (error.status === 401) this.onError(error);
      else setStatus(error.message, 'err', 'dialogueStatus');
    } finally {
      this.runBtn.disabled = !canWrite(this.getUser());
    }
  }

  renderResult(data) {
    this.resultBox.replaceChildren();

    const meta = DECISION_LABELS[data.decision] || {
      label: data.decision || '未知',
      kind: 'neutral',
    };

    const head = document.createElement('div');
    head.className = 'card-head-row';
    head.style.marginBottom = '12px';
    const h3 = document.createElement('h3');
    h3.textContent = '预演判定';
    head.append(h3, badge(meta.label, meta.kind));
    this.resultBox.appendChild(head);

    const cands = Array.isArray(data.candidates) && data.candidates.length
      ? data.candidates.map((c) => `${toolLabel(c)} (${c})`).join('、')
      : '无';

    const kv = document.createElement('div');
    kv.className = 'kv compact';
    fillKv(kv, [
      ['预演 ID', data.preview_id || '—'],
      ['测试角色', `${data.stage_name || data.stage_id}`],
      ['识别意图', data.intent || '—'],
      ['规则原因', data.reason_code || '—'],
      ['候选工具 / 动作', cands],
      [
        '脱敏参数',
        data.arguments && Object.keys(data.arguments).length
          ? JSON.stringify(data.arguments)
          : '无',
      ],
      ['是否需要确认', data.needs_confirmation ? '是' : '否'],
      ['模拟说明', data.simulated?.message || '—'],
    ]);
    this.resultBox.appendChild(kv);

    const fx = data.side_effects || {};
    const fxWrap = document.createElement('div');
    fxWrap.className = 'side-effect-grid';
    for (const [label, count] of [
      ['设备指令下发', fx.device_commands_sent ?? 0],
      ['外部网络调用', fx.external_calls ?? 0],
      ['正式会话写入', fx.sessions_written ?? 0],
      ['配置修改', fx.settings_modified ?? 0],
    ]) {
      const box = document.createElement('div');
      box.className = 'slab';
      const k = document.createElement('div');
      k.className = 'hint';
      k.textContent = label;
      const v = document.createElement('strong');
      v.className = 'mono';
      v.style.fontSize = '18px';
      v.textContent = String(count);
      box.append(k, v);
      fxWrap.appendChild(box);
    }
    this.resultBox.appendChild(fxWrap);
  }

  _sequenceTurns() {
    const turns = [];
    const lines = String(this.sequenceInput?.value || '').split(/\r?\n/);
    for (const raw of lines) {
      const text = raw.trim();
      if (!text) continue;
      if (text.length > 200) {
        return { turns, error: `第 ${turns.length + 1} 轮超过 200 字` };
      }
      turns.push({ text });
      if (turns.length > 12) break;
    }
    if (turns.length === 0) return { turns, error: '请至少输入一行模拟识别文本。' };
    if (turns.length > 12) return { turns, error: '一次最多预演 12 轮。' };
    return { turns, error: '' };
  }

  async runSequence() {
    if (!canWrite(this.getUser()) || !this.sequenceRunBtn) return;
    const { turns, error } = this._sequenceTurns();
    if (error) {
      setStatus(error, 'err', 'dialogueSequenceStatus');
      this.sequenceInput?.focus();
      return;
    }
    this.sequenceRunBtn.disabled = true;
    setStatus('正在隔离执行连续预演...', 'busy', 'dialogueSequenceStatus');
    try {
      const data = await this.api.dialoguePreviewSequence({
        dry_run: true,
        stage_id: this.roleSelect.value || undefined,
        fixture: this.sequenceFixture?.value || 'standard',
        turns,
      });
      this.renderSequenceResult(data);
      const pending = data.summary?.model_pending_turns || [];
      const timeouts = data.summary?.device_timeout_turns || [];
      let text = '连续预演完成，未产生任何真实副作用。';
      if (timeouts.length) text = `预演完成；第 ${timeouts.join('、')} 轮出现设备未确认。`;
      if (pending.length) {
        text += ` 第 ${pending.join('、')} 轮需要真实模型，已标记为待模型判断。`;
      }
      setStatus(text, pending.length || timeouts.length ? 'warn' : 'ok', 'dialogueSequenceStatus');
    } catch (err) {
      if (err.status === 401) this.onError(err);
      else setStatus(err.message, 'err', 'dialogueSequenceStatus');
    } finally {
      this.sequenceRunBtn.disabled = !canWrite(this.getUser());
    }
  }

  renderSequenceResult(data) {
    if (!this.sequenceResult) return;
    this.sequenceResult.replaceChildren();
    const summary = document.createElement('p');
    summary.className = 'hint';
    summary.textContent =
      `预演 ${data.preview_id || '—'} · 场景 ${data.fixture || '—'} · ` +
      `${data.turns?.length || 0} 轮 · 时钟 ${data.clock || '—'}`;
    this.sequenceResult.appendChild(summary);

    for (const turn of data.turns || []) {
      const box = document.createElement('div');
      box.className = 'card';
      box.style.cssText = 'padding:12px;margin-top:10px';
      const head = document.createElement('div');
      head.className = 'card-head-row';
      const h4 = document.createElement('h4');
      h4.textContent = `第 ${turn.index} 轮 · ${turn.text || ''}`;
      const pending = turn.simulated?.status === 'pending_model';
      const unconfirmed = turn.device_commit?.ack_status === 'unconfirmed';
      head.append(
        h4,
        badge(
          pending ? '待模型判断' : unconfirmed ? '设备未确认' : '已模拟',
          pending || unconfirmed ? 'warn' : 'ok',
        ),
      );
      box.appendChild(head);

      const candidates = (turn.candidates || []).length ? turn.candidates.join('、') : '无';
      const effective = (turn.effective_tools || []).length
        ? turn.effective_tools.map((n) => `${toolLabel(n)}(${n})`).join('、')
        : '无';
      const rejectedList = turn.rejected_reasons || turn.rejected || [];
      const rejected = rejectedList.length
        ? rejectedList.map((r) => `${r.tool}:${r.reason}`).join('、')
        : '无';
      const needs = (turn.needs || []).length
        ? turn.needs.map((n) => `${n.name}:${n.status}`).join('、')
        : '无';
      const calls = (turn.tool_calls || [])
        .map((c) => `${c.tool_name}:${c.status}`)
        .join('、') || '无';
      const dev = turn.device_commit || {};
      const kv = document.createElement('div');
      kv.className = 'kv compact';
      fillKv(kv, [
        ['判定 / 原因', `${turn.decision || '—'} / ${turn.reason_code || '—'}`],
        ['原候选工具', candidates],
        ['生效工具', effective],
        ['拒绝 / 过滤原因', rejected],
        ['脱敏参数', turn.arguments && Object.keys(turn.arguments).length ? JSON.stringify(turn.arguments) : '无'],
        ['诉求状态', needs],
        ['模拟调用', `${calls}（共 ${turn.tool_calls_count ?? 0} 次逻辑调用）`],
        ['版本变化', `局版本 ${turn.version_before ?? '—'} → ${turn.version_after ?? '—'}`],
        ['设备回执', `${dev.simulated_commands ?? 0} 条 / ${dev.ack_status || '未执行'}`],
        ['模拟回复', turn.reply || '—'],
      ]);
      box.appendChild(kv);
      this.sequenceResult.appendChild(box);
    }

    const fx = document.createElement('p');
    fx.className = 'hint';
    fx.style.marginTop = '10px';
    fx.textContent =
      '真实副作用：设备指令 0、外部调用 0、正式会话写入 0、配置修改 0。' +
      ' 上方“模拟调用”只发生在隔离会话内。';
    this.sequenceResult.appendChild(fx);
  }
}
