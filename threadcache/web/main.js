import { api, download, jsonRequest } from './http.js';
import { byId, showCatalog, showEvents, showOptions, showRun } from './render.js';

let run;
let cursor = 0;
let events = [];
let busy = false;
const path = (suffix = '') => `/api/runs/${run.id}${suffix}`;
const notice = byId('notice');

function message(text, error = false) {
  notice.textContent = text;
  notice.classList.toggle('error', error);
  notice.hidden = !text;
}

function controls() {
  for (const id of ['step', 'multi-step', 'export', 'more']) byId(id).disabled = busy || !run;
  for (const id of ['demo-start', 'demo-played', 'runs', 'import']) byId(id).disabled = busy;
  byId('create-form').querySelector('button').disabled = busy;
  byId('submit-form').querySelector('button').disabled = busy || !run;
  for (const button of byId('request-rows').querySelectorAll('button')) button.disabled = busy;
}

async function action(operation) {
  if (busy) return;
  busy = true;
  controls();
  message('');
  try {
    await operation();
  } catch (error) {
    if (error.code === 'stale_revision' && run) {
      try { await chooseRun(run.id); } catch { /* Keep the last readable snapshot. */ }
    }
    message(error.message, true);
  } finally {
    busy = false;
    controls();
  }
}

async function showRuns(selected) {
  const { runs } = await api('/api/runs');
  showOptions(byId('runs'), runs.map((record) => ({ value: record.id, label: record.id })), selected, '选择运行');
  return runs;
}

async function nextEvents() {
  const remaining = run.event_count - cursor;
  if (remaining > 0) {
    const response = await api(path(`/events?after=${cursor}&limit=${Math.min(remaining, 100)}`));
    events.push(...response.events);
    cursor = response.next;
  }
  showEvents(events, cursor < run.event_count);
}

async function display(snapshot, reset) {
  run = snapshot;
  if (reset) {
    cursor = 0;
    events = [];
    showEvents(events, false);
  }
  showRun(run, (id) => action(() => change({ kind: 'cancel', id })),
    (request) => action(() => openFork(request)));
  if (run) await nextEvents();
}

async function chooseRun(id) {
  const snapshot = id ? await api(`/api/runs/${id}`) : undefined;
  await display(snapshot, true);
}

async function change(command) {
  const snapshot = await api(path('/commands'), { revision: run.revision, command });
  await display(snapshot, false);
}

function openFork(request) {
  const form = byId('fork-form');
  form.elements.parent.value = request.id;
  form.elements.id.value = `${request.id}-fork`;
  byId('fork-caption').textContent =
    `从 ${request.id} 当前已生成的 ${request.output.length} 个词元处分叉（前缀共 ${request.prompt.length} 词元）`;
  form.open = true;
  form.elements.id.focus();
}

async function create(mode, values) {
  const snapshot = await api(mode ? '/api/demo' : '/api/runs', values);
  await showRuns(snapshot.id);
  await display(snapshot, true);
  message('已建立推理运行');
}

for (const [id, mode] of [['demo-start', 'start'], ['demo-played', 'played']]) {
  byId(id).addEventListener('click', () => action(() => {
    const suffix = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
    return create(mode, { id: `demo-${suffix}`, mode });
  }));
}
byId('runs').addEventListener('change', (event) => action(() => chooseRun(event.target.value)));
byId('step').addEventListener('click', () => action(() => change({ kind: 'advance', steps: 1 })));
byId('multi-step').addEventListener('click', () => action(() => change({ kind: 'advance', steps: 5 })));
byId('more').addEventListener('click', () => action(nextEvents));
byId('create-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const data = new FormData(event.target);
  const settings = { model: data.get('model') };
  for (const key of ['page_size', 'pages', 'lanes', 'token_budget']) settings[key] = Number(data.get(key));
  action(() => create(null, { id: data.get('id'), settings }));
});
byId('submit-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const data = new FormData(event.target);
  action(async () => {
    const pieces = data.get('prompt').split(/[,，\s]+/u).filter(Boolean);
    if (!pieces.length || pieces.some((piece) => !/^\d+$/.test(piece))) throw new Error('请以逗号或空格分隔词元编号');
    const request = { id: data.get('id'), prompt: pieces.map(Number) };
    for (const key of ['limit', 'patience', 'temperature', 'seed']) request[key] = Number(data.get(key));
    await change({ kind: 'submit', request });
    event.target.elements.id.value = '';
  });
});
byId('export').addEventListener('click', () => action(async () => {
  download(run.id, await api(path('/archive')));
}));
byId('fork-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const data = new FormData(event.target);
  action(async () => {
    await change({
      kind: 'fork', parent: data.get('parent'),
      branch: {
        id: data.get('id'), limit: Number(data.get('limit')),
        temperature: Number(data.get('temperature')), seed: Number(data.get('seed')),
      },
    });
    event.target.open = false;
  });
});
byId('import').addEventListener('click', () => byId('archive-file').click());
byId('archive-file').addEventListener('change', (event) => {
  const file = event.target.files[0];
  event.target.value = '';
  if (!file) return;
  action(async () => {
    byId('verification').textContent = '';
    if (file.size > 256 * 1024) throw new Error('档案超过 256 KiB');
    const verified = await jsonRequest('/api/replay', await file.text());
    byId('verification').textContent = `重算通过 · ${verified.revision} 个操作 · ${verified.snapshot.event_count} 条事件`;
  });
});

showRun();
showEvents([], false);
action(async () => {
  showCatalog(await api('/api/catalog'));
  const runs = await showRuns();
  if (runs.length) {
    const id = runs.at(-1).id;
    byId('runs').value = id;
    await chooseRun(id);
  }
});
