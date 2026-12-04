export const byId = (id) => document.getElementById(id);
const status = { queued: '排队', active: '生成中', completed: '完成', cancelled: '已撤销', expired: '过期' };
const reasons = { eos: '结束符', limit: '输出配额', operator: '人工撤销', queue_deadline: '排队期限',
  lanes: '活动名额不足', token_budget: '本步配额不足', page_budget: '可用页不足' };
const kinds = { opened: '绑定模型', queued: '请求入队', prefill: '预填充', decode: '解码', evict: '页回收',
  blocked: '暂缓接纳', tick: '步汇总', completed: '完成', cancelled: '撤销', expired: '过期', fork: '分叉' };
const pageKinds = { private: '私有', shared: '可共享', idle: '空闲' };

function node(tag, text, className = '') {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function emptyRow(columns, message) {
  const cell = node('td', message, 'empty');
  cell.colSpan = columns;
  const row = node('tr');
  row.append(cell);
  return row;
}

export function showOptions(target, options, selected, placeholder) {
  const children = options.map(({ value, label }) => new Option(label, value));
  if (placeholder) children.unshift(new Option(placeholder, ''));
  target.replaceChildren(...children);
  if (selected) target.value = selected;
}

export function showCatalog(catalog) {
  showOptions(byId('create-form').elements.model,
    catalog.models.map((model) => ({ value: model.name, label: model.label })), catalog.demo_settings.model);
  byId('legend').textContent = catalog.tokens.filter((token) => !token.eos)
    .map((token) => `${token.id} ${token.piece}`).join('　');
}

function requestRow(request, cancel, fork) {
  const row = node('tr');
  const state = node('td');
  state.append(node('span', status[request.status], `badge ${request.status}`));
  if (request.parent) state.append(node('span', `← ${request.parent}@${request.forked_at}`, 'lineage'));
  const prompt = node('td', request.prompt.join(' · '), 'mono');
  const output = node('td', request.text || '—', 'detail');
  output.title = request.output.join(' · ');
  const action = node('td');
  if (request.status === 'queued' || request.status === 'active') {
    const cancelButton = node('button', '撤销');
    cancelButton.type = 'button';
    cancelButton.setAttribute('aria-label', `撤销 ${request.id}`);
    cancelButton.addEventListener('click', () => cancel(request.id));
    action.append(cancelButton);
  }
  if (request.status === 'active' && request.output.length) {
    const forkButton = node('button', '分叉');
    forkButton.type = 'button';
    forkButton.setAttribute('aria-label', `分叉 ${request.id}`);
    forkButton.addEventListener('click', () => fork(request));
    action.append(forkButton);
  }
  row.append(node('td', request.id, 'mono'), state, prompt, output,
    node('td', reasons[request.reason] || '—'), action);
  return row;
}

function showPool(pool) {
  const pages = pool?.pages || [];
  byId('page-width').textContent = pool ? `每页 ${pool.page_size} 词元` : '—';
  const meter = pages.map((page) => node('span', undefined, page.kind));
  if (pool) {
    for (let i = 0; i < pool.reserved; i += 1) meter.push(node('span', undefined, 'reserved'));
    while (meter.length < pool.capacity) meter.push(node('span'));
  }
  byId('page-meter').replaceChildren(...meter);
  byId('page-summary').textContent = pool
    ? `${pool.materialized} 已落位 · ${pool.reserved} 已保留 · ${pool.capacity} 总容量 · 峰值 ${pool.peak_committed}`
    : '等待运行数据';
  const rows = pages.map((page) => {
    const row = node('li');
    const detail = page.owners.length ? page.owners.join('、') : '无持有者';
    const prefix = page.prefix_length === null ? '' : ` · 前缀 ${page.prefix_length}`;
    row.append(node('span', `#${page.number}`, 'mono'), node('span', pageKinds[page.kind]),
      node('span', `${detail} · [${page.tokens.join(', ')}]${prefix}`));
    return row;
  });
  if (!rows.length) rows.push(node('li', '暂无物理页', 'empty'));
  byId('page-rows').replaceChildren(...rows);
}

export function showRun(run, cancel) {
  byId('run-title').textContent = run?.id || '推理运行';
  byId('run-caption').textContent = run
    ? `${run.model.label} · 每步 ${run.settings.token_budget} 词元计算 · 操作游标 ${run.revision}`
    : '载入演示或创建一轮推理。';
  byId('tick').textContent = `步时钟 · ${run?.tick ?? '—'}`;
  const counts = Object.entries(status).map(([key, label]) => {
    const element = node('div');
    element.append(node('dt', label), node('dd', run?.counts[key] ?? '—'));
    return element;
  });
  byId('counts').replaceChildren(...counts);
  const requests = run?.requests.map((request) => requestRow(request, cancel, fork)) || [];
  byId('request-rows').replaceChildren(...(requests.length ? requests : [emptyRow(6, '暂无推理请求')]));
  showPool(run?.pool);
}

function eventDetails(event) {
  switch (event.kind) {
    case 'opened': return `权重指纹 ${event.signature.slice(0, 12)}`;
    case 'queued': return `排队截止于第 ${event.deadline} 步`;
    case 'prefill': return `计算 ${event.computed} · 复用 ${event.reused} · 物理页 ${event.chain.map((id) => `#${id}`).join(' ')}`;
    case 'decode': return `${event.piece || '结束符'} [${event.token}] · 概率 ${event.probability.toFixed(4)}`;
    case 'evict': return event.pages.map((id) => `#${id}`).join(' ');
    case 'fork': {
      const shared = event.shared_pages.map((id) => `#${id}`).join(' ') || '无';
      const promoted = event.promoted.map((id) => `#${id}`).join(' ') || '无';
      return `自位置 ${event.position} 分出 ${event.request} · 种子 ${event.seed} · 配额 +${event.limit} · 提升 ${promoted} · 共享 ${shared}`;
    }
    case 'blocked': return `${reasons[event.reason]} · 需要 ${event.pages_needed} 页 / ${event.prefill_cost} 词元`;
    case 'tick': return `解码 ${event.decoded} · 预填 ${event.prefill} · 剩余 ${event.remaining} · 页 ${event.materialized}+${event.reserved}`;
    default: return `${reasons[event.reason] || '—'} · 释放 ${event.freed.length} 页 · 归还 ${event.returned} 保留页`;
  }
}

export function showEvents(events, more) {
  const rows = events.map((event) => {
    const row = node('tr');
    row.append(node('td', event.tick, 'mono'), node('td', kinds[event.kind]),
      node('td', event.request || '—', 'mono'), node('td', eventDetails(event), 'detail'));
    return row;
  });
  byId('event-rows').replaceChildren(...(rows.length ? rows : [emptyRow(4, '暂无推理轨迹')]));
  byId('more').hidden = !more;
}
