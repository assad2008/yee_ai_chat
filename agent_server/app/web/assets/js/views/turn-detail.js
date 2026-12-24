import { badge, fillKv } from '../dom.js';
import { formatTime, toolLabel } from '../format.js';

const SPAN_META = {
  asr_tail: { label: '识别收尾', color: '#008678' },
  routing: { label: '路由', color: '#7397ee' },
  tool: { label: '工具调用', color: '#efb952' },
  query_phase: { label: '查询阶段', color: '#e18b45' },
  llm: { label: '模型生成', color: '#5b8def' },
  tts_first_frame: { label: '合成首帧', color: '#54cbaa' },
};

function spanMeta(name) {
  if (SPAN_META[name]) return SPAN_META[name];
  if (String(name).startsWith('tool:')) {
    return { label: `工具 ${String(name).slice(5)}`, color: '#efb952' };
  }
  return { label: name, color: '#6a7889' };
}

const OUTCOME_META = {
  success: { label: '处理成功', kind: 'ok' },
  fallback: { label: '已回退', kind: 'warn' },
  error: { label: '处理失败', kind: 'err' },
  cancelled: { label: '已取消', kind: 'neutral' },
  denied: { label: '已拦截', kind: 'warn' },
};

const ROUTE_LABELS = {
  tool: '工具调用',
  device: '设备控制',
  llm: '模型回复',
  clarify: '澄清确认',
  safety: '安全保护',
  chat: '普通对话',
};

const ACK_LABELS = {
  pending: '等待回执',
  unconfirmed: '未确认',
  confirmed: '已确认',
  failed: '执行失败',
};

function hasOverlap(spans) {
  if (spans.length < 2) return false;
  const sorted = [...spans].sort((a, b) => a.start_ms - b.start_ms);
  for (let i = 1; i < sorted.length; i += 1) {
    if (sorted[i].start_ms < sorted[i - 1].end_ms) return true;
  }
  return false;
}

function buildTimeline(spans, firstAudioMs) {
  const wrap = document.createElement('div');
  wrap.className = 'turn-trace';

  const head = document.createElement('div');
  head.className = 'card-head-row';
  head.style.marginBottom = '10px';
  const title = document.createElement('h3');
  title.textContent = '首响耗时';
  const amount = document.createElement('strong');
  amount.className = 'trace-amount';
  amount.textContent = firstAudioMs !== null && firstAudioMs !== undefined
    ? `${firstAudioMs} ms`
    : '未采集';
  head.append(title, amount);
  wrap.appendChild(head);

  const valid = (spans || []).filter(
    (s) =>
      s &&
      Number.isFinite(Number(s.start_ms)) &&
      Number.isFinite(Number(s.end_ms)) &&
      Number(s.end_ms) >= Number(s.start_ms),
  );
  if (!valid.length) {
    const empty = document.createElement('p');
    empty.className = 'hint';
    empty.textContent = '未采集到分段耗时区间。';
    wrap.appendChild(empty);
    return wrap;
  }

  const overlapping = hasOverlap(valid);
  const maxEnd = Math.max(
    firstAudioMs || 0,
    ...valid.map((s) => Number(s.end_ms)),
    1,
  );

  if (overlapping) {
    const note = document.createElement('p');
    note.className = 'hint';
    note.style.marginBottom = '8px';
    note.textContent = '检测到并行阶段，以下按共享时间轴展示各段起止偏移（不重复求和）。';
    wrap.appendChild(note);

    const gantt = document.createElement('div');
    gantt.className = 'gantt-list';
    for (const s of valid) {
      const meta = spanMeta(s.name);
      const start = Number(s.start_ms);
      const end = Number(s.end_ms);
      const row = document.createElement('div');
      row.className = 'gantt-row';

      const lbl = document.createElement('span');
      lbl.className = 'gantt-label';
      lbl.textContent = meta.label;

      const track = document.createElement('div');
      track.className = 'gantt-track';
      const seg = document.createElement('i');
      seg.style.left = `${(start / maxEnd) * 100}%`;
      seg.style.width = `${Math.max(1.5, ((end - start) / maxEnd) * 100)}%`;
      seg.style.background = meta.color;
      track.appendChild(seg);

      const val = document.createElement('span');
      val.className = 'gantt-val mono';
      val.textContent = `${start}–${end} ms`;

      row.append(lbl, track, val);
      gantt.appendChild(row);
    }
    wrap.appendChild(gantt);
  } else {
    const bar = document.createElement('div');
    bar.className = 'turn-stages';
    const legend = document.createElement('div');
    legend.className = 'turn-legend';

    for (const s of valid) {
      const dur = Math.max(0, Number(s.end_ms) - Number(s.start_ms));
      const meta = spanMeta(s.name);
      if (dur > 0) {
        const seg = document.createElement('i');
        seg.style.flex = String(dur);
        seg.style.background = meta.color;
        seg.title = `${meta.label} ${dur} ms`;
        bar.appendChild(seg);
      }
      const item = document.createElement('span');
      const sw = document.createElement('i');
      sw.style.background = meta.color;
      item.append(sw, document.createTextNode(`${meta.label} ${dur} ms`));
      legend.appendChild(item);
    }
    wrap.append(bar, legend);
  }

  return wrap;
}

export function renderTurnDetail(container, turn, tz) {
  if (!container) return;
  container.replaceChildren();

  if (!turn) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const h3 = document.createElement('h3');
    h3.textContent = '选择左侧一轮对话查看详情';
    const p = document.createElement('p');
    p.className = 'hint';
    p.textContent = '展示当时的角色、工具终态、设备回执和耗时区间。';
    empty.append(h3, p);
    container.appendChild(empty);
    return;
  }

  const head = document.createElement('div');
  head.className = 'card-head-row';
  const titleWrap = document.createElement('div');
  const h2 = document.createElement('h2');
  h2.textContent = '单轮详情';
  const sub = document.createElement('p');
  sub.className = 'card-desc mono';
  sub.textContent =
    `${turn.device_id || '未知设备'} · ${turn.stage_id || '当时角色未记录'} · ` +
    formatTime(turn.committed_at, tz);
  titleWrap.append(h2, sub);

  const outMeta = OUTCOME_META[turn.outcome] || { label: turn.outcome || '未知', kind: 'neutral' };
  head.append(titleWrap, badge(outMeta.label, outMeta.kind));
  container.appendChild(head);

  // Energy envelope: ONLY render when real采集 data exists (never synthesize).
  if (Array.isArray(turn.energy_envelope) && turn.energy_envelope.length > 0) {
    const envNote = document.createElement('p');
    envNote.className = 'hint';
    envNote.textContent = `已采集音量包络（${turn.energy_envelope.length} 点）。`;
    container.appendChild(envNote);
  }

  const toolCalls = Array.isArray(turn.tool_calls) ? turn.tool_calls : [];
  let toolNode;
  if (toolCalls.length > 0) {
    toolNode = document.createElement('div');
    toolNode.className = 'stack dense';
    toolNode.style.gap = '6px';
    for (const call of toolCalls) {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'center';
      row.style.gap = '8px';
      row.style.flexWrap = 'wrap';
      const label = document.createElement('span');
      label.textContent = `${toolLabel(call.tool_name)} (${call.tool_name})`;
      const kind =
        call.status === 'success'
          ? 'ok'
          : call.status === 'timeout' || call.status === 'denied'
            ? 'warn'
            : 'err';
      const text =
        {
          success: '成功',
          failed: '失败',
          timeout: '超时',
          denied: '已拒绝',
          cancelled: '已取消',
        }[call.status] || call.status;
      row.append(label, badge(text, kind));
      if (call.duration_ms !== null && call.duration_ms !== undefined) {
        const ms = document.createElement('small');
        ms.className = 'hint mono';
        ms.textContent = `${call.duration_ms} ms`;
        row.appendChild(ms);
      }
      if (Array.isArray(call.argument_keys) && call.argument_keys.length) {
        const args = document.createElement('small');
        args.className = 'hint mono';
        args.title = call.arguments_digest ? `参数指纹 ${call.arguments_digest}` : '';
        args.textContent = `参数键：${call.argument_keys.join(', ')}`;
        row.appendChild(args);
      }
      toolNode.appendChild(row);
    }
  } else if (turn.tool_name) {
    toolNode = `${toolLabel(turn.tool_name)} (${turn.tool_name})`;
  } else {
    toolNode = ROUTE_LABELS[turn.route] || turn.route || '—';
  }

  const kv = document.createElement('div');
  kv.className = 'kv';
  const rows = [
    ['用户输入', turn.user_summary || '（无摘要）'],
    ['处理方式', toolNode],
    ['回复摘要', turn.reply_summary || '—'],
    [
      '设备控制命令',
      turn.device_commands_sent > 0
        ? [
            `${turn.device_commands_sent} 条 `,
            badge(
              ACK_LABELS[turn.device_ack_status] || '未确认',
              turn.device_ack_status === 'confirmed' ? 'ok' : 'warn',
            ),
          ]
        : '0 条',
    ],
  ];
  const needs = Array.isArray(turn.query_needs) ? turn.query_needs : [];
  if (needs.length) {
    const names = { weather: '天气', rain: '降水', clothing: '穿衣', air_quality: '空气质量', calculation: '计算' };
    const states = {
      plan_disabled: '组合查询已关闭', ok: '已完成', timeout: '超时', error: '查询失败', invalid_location: '城市不符',
      invalid_date: '日期不符', missing_fields: '数据不全', unsupported_range: '超出预报范围',
      unsupported_capability: '工具不可用', unsupported_future: '仅支持当前实况',
    };
    const sources = {
      forecast_for_target_date: '逐日预报', life_index_today: '今日生活指数',
      suggestion_from_temperature_wind_and_rain: '综合气温、风雨推算',
      current_air: '空气实况', calculate_result: '计算器', unavailable_future: '仅提供实况',
      unavailable_capability: '能力不可用', out_of_range: '超出范围',
    };
    const details = document.createElement('div');
    for (const need of needs) {
      const row = document.createElement('div');
      row.textContent = [need.city, names[need.name] || need.name, states[need.status] || need.status,
        need.answer_source !== need.status && (sources[need.answer_source] || need.answer_source)].filter(Boolean).join(' · ');
      details.appendChild(row);
    }
    rows.push(['逐项结果', details], ['组合查询', '' + turn.query_elapsed_ms + ' ms · 去重 ' + turn.query_dedup_hits + ' 次']);
  } else if (turn.query_incomplete?.length) {
    rows.push(['未完成查询', turn.query_incomplete.join('、')]);
  }
  fillKv(kv, rows);
  container.appendChild(kv);

  const hr = document.createElement('hr');
  container.appendChild(hr);
  container.appendChild(buildTimeline(turn.spans || [], turn.first_audio_ms));

  if (turn.session_id) {
    const foot = document.createElement('div');
    foot.className = 'card-foot';
    const link = document.createElement('a');
    link.className = 'table-link';
    link.href = '/admin/sessions/' + encodeURIComponent(turn.session_id);
    link.textContent = `查看所属会话 #${turn.session_id} →`;
    const tid = document.createElement('small');
    tid.className = 'hint mono';
    tid.textContent = `轮次 ID：${turn.turn_id}`;
    foot.append(link, tid);
    container.appendChild(foot);
  }
}

export function routeShortLabel(route, toolName) {
  if (toolName) return toolLabel(toolName);
  return ROUTE_LABELS[route] || route || '对话';
}
