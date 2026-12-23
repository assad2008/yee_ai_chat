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

    this._renderExamples();
    this.runBtn.addEventListener('click', () => this.run());
    this.input.addEventListener('keydown', (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
        this.run();
      }
    });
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
    this.resultBox.replaceChildren();
    setStatus(message, 'err', 'dialogueStatus');
  }

  renderIdle() {
    const writer = canWrite(this.getUser());
    this.runBtn.disabled = !writer;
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
}
