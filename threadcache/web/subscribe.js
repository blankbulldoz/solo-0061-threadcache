// 弦栈 SSE 订阅页：一次连接接收词元与终止事件，EventSource 自动带
// Last-Event-ID 重连；右侧轮询订阅积压统计，观察有界上限与溢出记录。
const $ = (id) => document.getElementById(id);

const runInput = $('run-id');
const afterInput = $('after');
const capacityInput = $('capacity');
const connectButton = $('connect');
const disconnectButton = $('disconnect');
const notice = $('notice');
const connState = $('conn-state');
const cursorReadout = $('cursor-readout');
const requestCards = $('request-cards');
const eventRows = $('event-rows');
const subRows = $('sub-rows');

const TERMINAL = new Set(['completed', 'cancelled', 'expired']);
const MAX_LOG_ROWS = 400;
let source = null;
let lastSeq = Number(afterInput.value) || 0;
const requests = new Map();

function message(text, error = false) {
  notice.textContent = text;
  notice.classList.toggle('error', error);
  notice.hidden = !text;
}

function setConnState(text, cls) {
  connState.textContent = text;
  connState.className = `badge ${cls || ''}`.trim();
}

function loadRuns() {
  const requested = new URLSearchParams(location.search).get('run');
  if (requested) runInput.value = requested;
  fetch('/api/runs')
    .then((r) => r.json())
    .then((data) => {
      const runs = data.runs || [];
      $('run-list').innerHTML = runs
        .map((run) => `<option value="${run.id}"></option>`)
        .join('');
      const ids = new Set(runs.map((run) => run.id));
      if (!ids.has(runInput.value) && runs.length) runInput.value = runs.at(-1).id;
    })
    .catch(() => { /* 统计轮询会继续提示服务状态 */ });
}

function detailFor(row) {
  if (row.kind === 'decode') {
    return `draw ${row.draw} · token ${row.token}${row.piece ? ` · ${row.piece}` : ''}`;
  }
  if (TERMINAL.has(row.kind)) {
    return `reason=${row.reason ?? ''} · output=[${(row.output || []).join(',')}]`;
  }
  if (row.kind === 'queued') return `deadline=${row.deadline}`;
  if (row.kind === 'prefill') return `computed=${row.computed} reused=${row.reused} chain=[${(row.chain || []).join(',')}]`;
  if (row.kind === 'tick') return `decoded=${row.decoded} admitted=${row.admitted}`;
  if (row.kind === 'blocked') return `reason=${row.reason}`;
  if (row.kind === 'evict') return `pages=[${(row.pages || []).join(',')}]`;
  return '';
}

function appendEventRow(row) {
  const tr = document.createElement('tr');
  const cells = [
    row.seq ?? '—',
    row.tick ?? '—',
    row.kind ?? '?',
    row.request ?? '',
    detailFor(row),
  ];
  cells.forEach((value, index) => {
    const td = document.createElement('td');
    td.textContent = String(value);
    if (index === 2) td.className = `kind kind-${row.kind}`;
    tr.appendChild(td);
  });
  eventRows.prepend(tr); // 最新在最上，便于边生成边看
  while (eventRows.children.length > MAX_LOG_ROWS) {
    eventRows.lastElementChild?.remove();
  }
}

function renderRequestCards() {
  if (!requests.size) return;
  requestCards.innerHTML = '';
  for (const [id, state] of requests) {
    const card = document.createElement('article');
    card.className = 'request-card';
    const head = document.createElement('div');
    head.className = 'request-card-head';
    const title = document.createElement('strong');
    title.textContent = id;
    const status = document.createElement('span');
    if (state.terminal) {
      status.className = `badge ${state.terminal.kind}`;
      status.textContent = `${state.terminal.kind} · ${state.terminal.reason}`;
    } else {
      status.className = 'badge active';
      status.textContent = '生成中';
    }
    head.append(title, status);
    const chips = document.createElement('div');
    chips.className = 'token-chips';
    for (const token of state.tokens) {
      const chip = document.createElement('span');
      chip.className = 'token-chip';
      chip.title = `seq ${token.seq} · draw ${token.draw} · token ${token.token}`;
      chip.textContent = token.piece || token.token;
      chips.appendChild(chip);
    }
    if (state.terminal) {
      const boundary = document.createElement('p');
      boundary.className = 'muted terminal-boundary';
      boundary.textContent = `终止边界：事件 #${state.terminal.seq} ${state.terminal.kind}/${state.terminal.reason}，`
        + `最终词元 [${state.terminal.output.join(',')}]`;
      card.append(head, chips, boundary);
    } else {
      card.append(head, chips);
    }
    requestCards.appendChild(card);
  }
}

function handleData(row) {
  if (typeof row.seq === 'number') {
    lastSeq = Math.max(lastSeq, row.seq);
    cursorReadout.textContent = `最后游标 #${lastSeq}`;
  }
  appendEventRow(row);
  if (row.request) {
    const state = requests.get(row.request) || { tokens: [], terminal: null };
    if (row.kind === 'decode') {
      state.tokens.push({ seq: row.seq, draw: row.draw, token: row.token, piece: row.piece || '' });
    } else if (TERMINAL.has(row.kind)) {
      state.terminal = { seq: row.seq, kind: row.kind, reason: row.reason, output: row.output || [] };
    }
    requests.set(row.request, state);
    renderRequestCards();
  }
}

function connect() {
  const run = runInput.value.trim();
  if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(run)) {
    message('请输入合法的运行编号（小写字母、数字、下划线或连字符）', true);
    return;
  }
  disconnect();
  requests.clear();
  eventRows.innerHTML = '';
  lastSeq = Number(afterInput.value) || 0;
  cursorReadout.textContent = `最后游标 #${lastSeq}`;
  let url = `/api/runs/${encodeURIComponent(run)}/stream?after=${lastSeq}&label=page-${Math.random().toString(36).slice(2, 8)}`;
  const capacity = Number(capacityInput.value);
  if (Number.isInteger(capacity) && capacity > 0) url += `&capacity=${capacity}`;

  setConnState('连接中…', '');
  message(`正在订阅 ${url}`);
  source = new EventSource(url);

  source.addEventListener('hello', (event) => {
    const data = JSON.parse(event.data);
    setConnState(`已连接 ${data.subscription}（上限 ${data.capacity}）`, 'active');
    message(`已订阅运行 ${data.run}：快照游标 ${data.snapshot_total}，`
      + `回放 ${data.after} 之后的事件，随后切换实时。`);
  });
  source.addEventListener('replay-done', (event) => {
    const data = JSON.parse(event.data);
    message(`历史回放完成，水位 #${data.through}；后续为实时事件（按序号去重，不会重复）。`);
  });
  source.addEventListener('resync', (event) => {
    const data = JSON.parse(event.data);
    message(`订阅积压溢出（dropped=${data.dropped}/${data.capacity}），服务端要求 resync；`
      + 'EventSource 将用 Last-Event-ID 自动带游标重连并从持久记录补齐。', true);
  });
  for (const kind of ['opened', 'queued', 'prefill', 'decode', 'tick', 'blocked', 'evict',
    'completed', 'cancelled', 'expired']) {
    source.addEventListener(kind, (event) => {
      try { handleData(JSON.parse(event.data)); } catch { /* 忽略无法解析的帧 */ }
    });
  }
  source.onopen = () => setConnState('已连接', 'active');
  source.onerror = () => {
    if (source && source.readyState === EventSource.CONNECTING) {
      setConnState('重连中…', '');
      message('连接中断，EventSource 正用最后事件 id 自动重连补齐…');
    } else if (source && source.readyState === EventSource.CLOSED) {
      setConnState('已断开', 'cancelled');
    }
  };
  connectButton.disabled = true;
  disconnectButton.disabled = false;
  runInput.disabled = true;
  afterInput.disabled = true;
  capacityInput.disabled = true;
  pollStats();
}

function disconnect() {
  if (source) {
    source.close();
    source = null;
  }
  connectButton.disabled = false;
  disconnectButton.disabled = true;
  runInput.disabled = false;
  afterInput.disabled = false;
  capacityInput.disabled = false;
  setConnState('未连接', '');
}

function renderStats(payload) {
  const rows = [...(payload.subscriptions || []), ...(payload.recent || [])];
  if (!rows.length) {
    subRows.innerHTML = '<tr><td colspan="6" class="empty">当前没有订阅</td></tr>';
    return;
  }
  subRows.innerHTML = '';
  for (const sub of rows) {
    const tr = document.createElement('tr');
    if (sub.overflow) tr.className = 'backlog-overflow';
    const values = [
      `${sub.label || sub.id} <span class="mono muted">${sub.id}</span>`,
      sub.close_reason ? `${sub.state} / ${sub.close_reason}` : sub.state,
      `${sub.queued}/${sub.capacity}`,
      String(sub.high_water),
      String(sub.dropped),
      sub.close_reason || '—',
    ];
    for (const value of values) {
      const td = document.createElement('td');
      td.innerHTML = value;
      tr.appendChild(td);
    }
    subRows.appendChild(tr);
  }
}

async function pollStats() {
  const run = runInput.value.trim();
  if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(run)) return;
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(run)}/subscriptions`);
    if (response.ok) renderStats(await response.json());
  } catch { /* 网络抖动时下一轮再试 */ }
}

connectButton.addEventListener('click', connect);
disconnectButton.addEventListener('click', () => {
  disconnect();
  message('已断开订阅（服务端记录保留，可用 after 或 Last-Event-ID 续读）。');
});
$('clear-log').addEventListener('click', () => { eventRows.innerHTML = ''; });
$('refresh-stats').addEventListener('click', pollStats);
setInterval(() => { if (source) pollStats(); }, 500);

loadRuns();
pollStats();
