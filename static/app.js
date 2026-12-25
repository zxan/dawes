'use strict';

const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];

const PAGES = ['overview', 'services', 'pinger', 'crawler', 'report'];
const STATES = {
  steady:       ['Always alive', 'Answered every check so far'],
  intermittent: ['Alive, with misses', 'Answered the last check but missed an earlier one'],
  lost:         ['Down, was alive', 'Answered before, but not at the last check'],
  never:        ['Never answered', 'Has not answered any check'],
  unchecked:    ['Not checked yet', 'Added since the last check'],
};
const INTERVALS = {
  live: [900, 1800, 3600, 10800, 21600, 43200, 86400],
  demo: [5, 15, 60],
};

const view = { page: 1, search: '', state: '', sort: 'uptime', dir: 'desc' };
let app = null;       // the last /api/status
let cycles = [];
let reportText = '';
let plot = null;      // geometry of the drawn chart, for the pointer and keys
let cursor = null;    // index into plot.slots

/* ---------- helpers ---------- */

function node(tag, props = {}, ...children) {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children);
  return el;
}
const cell = (value, className = '') => node('td', { className, textContent: value });
function svg(tag, attrs = {}, text) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
  if (text !== undefined) el.textContent = text;
  return el;
}
// Early rows were stored as UTC without an offset; read them as UTC, not local.
const time = (iso) => Date.parse(/(Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : iso + 'Z');
const format = (options) => new Intl.DateTimeFormat('en-GB', options);
const full = format({ day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const short = format({ day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const day = format({ day: 'numeric', month: 'short', year: 'numeric' });
const clock = format({ hour: '2-digit', minute: '2-digit', second: '2-digit' });
const stamp = (iso) => iso ? full.format(time(iso)) : 'Never';
const percent = (part, whole) => (whole ? part / whole * 100 : 0).toFixed(1) + '%';
const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;
function duration(seconds) {
  if (seconds < 90) return plural(Math.max(0, Math.round(seconds)), 'second');
  if (seconds < 5400) return plural(Math.round(seconds / 60), 'minute');
  if (seconds < 129600) return plural(Math.round(seconds / 3600), 'hour');
  return plural(Math.round(seconds / 86400), 'day');
}
const since = (unix) => Date.now() / 1000 - unix;

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `The app returned an error (${response.status}).`);
  return data;
}
function notify(text, isError = false) {
  $('notice').textContent = text;
  $('notice').classList.toggle('error', isError);
  $('notice').hidden = !text;
  clearTimeout(notify.timer);
  if (text && !isError) notify.timer = setTimeout(() => notify(''), 6000);
}
async function copy(text, done) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {  // some desktop web views only allow the older way
    const area = node('textarea', { value: text });
    document.body.append(area);
    area.select();
    const copied = document.execCommand('copy');
    area.remove();
    if (!copied) { notify('The address could not be copied.', true); return; }
  }
  notify(done);
}

/* ---------- pages ---------- */

const currentPage = () => PAGES.find((p) => '#' + p === location.hash) || 'overview';
function showPage() {
  const page = currentPage();
  for (const name of PAGES) $('page-' + name).hidden = name !== page;
  for (const link of all('nav a')) {
    if (link.hash === '#' + page) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  scrollTo(0, 0);
  if (page === 'overview') drawChart();
  if (page === 'report') loadReport().catch(offline);
  loadActivity().catch(() => {});
}
addEventListener('hashchange', showPage);

/* ---------- jobs: status, progress, start and stop ---------- */

function pingerText(p) {
  if (p.stopping) return 'Stopping.';
  if (p.progress) {
    const c = p.progress;
    if (!c.tried) return 'Starting a check. Confirming that Tor works first.';
    if (c.tried < c.total) return `Checking services: ${c.tried} of ${c.total}.`;
    return `Trying the ones that did not answer once more: ${c.retried} of ${c.retries}.`;
  }
  const next = p.next_run ? ` Next check in ${duration(p.next_run - Date.now() / 1000)}.` : '';
  if (p.error) return p.error + next;
  if (p.running) return next ? 'Running.' + next : 'Starting a check.';
  return 'Stopped. No checks are scheduled.';
}
function crawlerText(c) {
  const p = c.progress;
  if (c.stopping) return 'Stopping.';
  if (c.running) {
    return p.level_total
      ? `Level ${p.depth} of ${p.max_depth}: ${p.level_done} of ${plural(p.level_total, 'page')} read.`
      : 'Starting. Confirming that Tor works first.';
  }
  if (c.error) return c.error;
  if (p && p.outcome === 'completed') return `Finished. Added ${plural(p.added, 'new service')}.`;
  if (p && p.outcome === 'stopped') return `Stopped early. The ${plural(p.added, 'new service')} found so far were kept.`;
  if (app.mode === 'demo') return 'Switch to live data to run the crawler.';
  return 'Stopped. No crawl has run since the app was opened.';
}
function fraction(name, progress) {
  if (!progress) return null;
  if (name === 'crawler') return progress.level_total ? progress.level_done / progress.level_total : 0;
  return (progress.tried + progress.retried) / Math.max(1, progress.total + progress.retries);
}
function stats(id, rows) {
  $(id).replaceChildren(...rows.map(([label, value]) =>
    node('div', {}, node('dt', { textContent: label }), node('dd', { textContent: value }))));
}

function renderStatus(s) {
  document.body.dataset.mode = s.mode;
  if (document.activeElement !== $('mode')) $('mode').value = s.mode;
  $('tor-state').textContent = s.tor ? 'Running' : 'Not running';
  $('tor-start').hidden = s.tor;

  const texts = { pinger: pingerText(s.pinger), crawler: crawlerText(s.crawler) };
  for (const name of ['pinger', 'crawler']) {
    const job = s[name];
    $('nav-' + name).textContent = job.stopping ? 'Stopping' : job.running ? 'Running' : 'Stopped';
    for (const el of all(`[data-text="${name}"]`)) el.textContent = texts[name];
    for (const el of all(`[data-start="${name}"]`)) {
      el.disabled = busy || job.running || (name === 'crawler' && s.mode === 'demo');
    }
    for (const el of all(`[data-stop="${name}"]`)) el.disabled = busy || !job.running || job.stopping;
    const done = job.running ? fraction(name, job.progress) : null;
    for (const el of all(`[data-meter="${name}"]`)) {
      el.hidden = done === null;
      el.firstElementChild.style.width = `${(done || 0) * 100}%`;
    }
  }

  const c = s.pinger.progress;
  const last = cycles.filter((x) => x.status === 'completed').at(-1);
  $('pinger-title').textContent = c || !last ? 'Current check' : 'Last completed check';
  if (c && c.total) {
    stats('pinger-stats', [
      ['Alive', c.alive], ['No answer', c.dead],
      ['Checked once', `${c.tried} of ${c.total}`], ['Second tries', `${c.retried} of ${c.retries}`],
      ['Time taken', duration(since(c.started))]]);
  } else if (last) {
    stats('pinger-stats', [
      ['Alive', last.alive], ['No answer', last.total - last.alive],
      ['Went down', last.died], ['Came back', last.returned], ['Started', short.format(time(last.started_at))]]);
  } else stats('pinger-stats', []);

  const p = s.crawler.progress;
  $('crawler-title').textContent = p && !s.crawler.running ? 'Last crawl' : 'Current crawl';
  stats('crawler-stats', p && p.fetched !== undefined ? [
    ['New services', p.added], ['Addresses found', p.found],
    ['Pages read', p.fetched], ['Pages failed', p.failed],
    ['Time taken', duration((p.ended || Date.now() / 1000) - p.started)]] : []);

  renderSettings(s);
}

let busy = false;
async function act(path, body, message) {
  busy = true;
  if (app) renderStatus(app);
  try {
    await api(path, body);
    notify(message || '');
  } catch (error) {
    notify(error.message, true);
  } finally {
    busy = false;
    await poll();
  }
}
const JOB_MESSAGES = {
  pinger: ['Pinger started.', 'Pinger stopped. An unfinished check is recorded as a gap.'],
  crawler: ['Crawler started.', 'Crawler stopped. The services it found were kept.'],
};
for (const [i, verb] of ['start', 'stop'].entries()) {
  for (const button of all(`[data-${verb}]`)) {
    const job = button.dataset[verb];
    button.addEventListener('click', async () => {
      // Start uses what the form shows, so unsaved edits are not silently ignored.
      if (verb === 'start' && !(await saveForm(job))) return;
      act(`/api/${job}/${verb}`, {}, JOB_MESSAGES[job][i]);
    });
  }
}
$('mode').addEventListener('change', (event) => {
  const mode = event.target.value;
  event.target.blur();
  view.page = 1;
  dirty.clear();
  act('/api/mode', { mode }, mode === 'demo' ? 'Showing demo data.' : 'Showing live data. Start the pinger to continue measuring.');
});
$('tor-start').addEventListener('click', () => act('/api/tor/start', {}, 'Tor started.'));
$('demo-reset').addEventListener('click', () => act('/api/demo/reset', {}, 'Demo data reset.'));

/* ---------- settings ---------- */

const dirty = new Set();  // forms being edited; polling must not overwrite them
const forms = { pinger: $('pinger-form'), crawler: $('crawler-form') };

function renderSettings(s) {
  const values = { ...s.settings, interval: s.pinger.interval, seeds: s.settings.seeds.join('\n') };
  const select = forms.pinger.elements.interval;
  const choices = [...new Set([...INTERVALS[s.mode], values.interval])].sort((a, b) => a - b);
  if (select.dataset.choices !== String(choices)) {
    select.dataset.choices = String(choices);
    select.replaceChildren(...choices.map((v) => node('option', { value: v, textContent: duration(v) })));
  }
  for (const [name, form] of Object.entries(forms)) {
    if (!dirty.has(name)) {
      for (const field of form.elements) {
        if (!field.name) continue;
        if (field.type === 'checkbox') field.checked = values[field.name];
        else if (field.value !== String(values[field.name])) field.value = values[field.name];
      }
    }
  }
  $('seeds-field').hidden = forms.crawler.elements.crawl_from.value !== 'seeds';
}
async function saveForm(name) {
  const form = forms[name];
  if (!dirty.has(name)) return true;
  if (!form.reportValidity()) {
    notify(`Correct the ${name} settings first.`, true);
    return false;
  }
  const values = {};
  for (const field of form.elements) {
    if (field.name) values[field.name] = field.type === 'checkbox' ? field.checked : field.value;
  }
  if (values.crawl_from === 'tracked') delete values.seeds;
  try {
    await api('/api/settings', values);
    dirty.delete(name);
    return true;
  } catch (error) {
    notify(error.message, true);
    return false;
  }
}
for (const [name, form] of Object.entries(forms)) {
  form.addEventListener('input', () => {
    dirty.add(name);
    $('seeds-field').hidden = forms.crawler.elements.crawl_from.value !== 'seeds';
  });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (await saveForm(name)) {
      notify(app && app[name].running ? 'Settings saved. They apply from the next run.' : 'Settings saved.');
      poll();
    }
  });
}

async function loadActivity() {
  const job = currentPage();
  if (job !== 'pinger' && job !== 'crawler') return;
  const lines = await api('/api/activity?job=' + job);
  $('log-' + job).replaceChildren(...(lines.length
    ? lines.map((line) => node('tr', {}, cell(clock.format(line.time * 1000)), cell(line.text)))
    : [node('tr', {}, node('td', { className: 'empty', textContent: 'Nothing yet.' }))]));
}

/* ---------- overview ---------- */

function renderSummary(s) {
  const latest = cycles.filter((c) => c.status === 'completed').at(-1);
  $('last-check').textContent = latest
    ? `Last completed check: ${stamp(latest.started_at)}` : 'No check has been completed yet.';
  $('figures').replaceChildren(...[
    ['Services tracked', s.total],
    ['Alive at last check', s.current_alive, percent(s.current_alive, s.total)],
    ['Ever alive', s.ever_alive, percent(s.ever_alive, s.total)],
    ['Churned at least once', s.churned, percent(s.churned, s.total)],
  ].map(([label, value, share]) => node('div', {}, node('dt', { textContent: label }),
    node('dd', { textContent: value }, ...(share ? [node('small', { textContent: share })] : [])))));

  const shown = Object.keys(STATES).filter((key) => s.states[key] || key !== 'unchecked');
  $('state-body').replaceChildren(...shown.map((key) => {
    const name = node('button', { type: 'button', className: 'link', title: 'Show these services' }, stateLabel(key));
    name.addEventListener('click', () => {
      Object.assign(view, { state: key, page: 1 });
      $('state-filter').value = key;
      loadServices();
      location.hash = '#services';
    });
    return node('tr', {}, node('td', {}, name), cell(STATES[key][1], 'muted wrap'),
      cell(s.states[key], 'n'), cell(percent(s.states[key], s.total), 'n'));
  }));
  $('state-filter').replaceChildren(node('option', { value: '', textContent: 'All states' }),
    ...shown.map((key) => node('option', { value: key, textContent: STATES[key][0] })));
  $('state-filter').value = view.state;
}
const stateLabel = (key) => node('span', { className: 'state' }, node('i', { className: key }), STATES[key][0]);

// Completed checks and the gaps between them. A run of failed cycles is one gap,
// and so is a wait far longer than the waits on either side of it. Comparing
// neighbours, not an average, keeps a changed interval from looking like gaps.
function buildSlots() {
  const done = cycles.filter((c) => c.status === 'completed');
  const waits = done.slice(1).map((c, i) => time(c.started_at) - time(done[i].started_at));
  const isHole = (i) => waits.length > 1 && waits[i] > 3 * Math.max(waits[i - 1] ?? 0, waits[i + 1] ?? 0);
  const slots = [];
  let failed = 0, previous = null, index = 0;
  for (const c of cycles) {
    if (c.status !== 'completed') { failed += 1; continue; }
    if (failed || (previous && isHole(index - 1))) slots.push({ gap: true, failed, from: previous, to: c });
    slots.push({ cycle: c });
    previous = c;
    failed = 0;
    index += 1;
  }
  if (failed) slots.push({ gap: true, failed, from: previous, to: null });
  return slots;
}
function gapText(slot) {
  const failed = slot.failed ? plural(slot.failed, 'unfinished check') : 'No checks ran';
  if (slot.from && slot.to) {
    return `${failed}. Nothing measured for ${duration((time(slot.to.started_at) - time(slot.from.started_at)) / 1000)}.`;
  }
  return `${failed} ${slot.to ? 'before the first completed one' : 'since the last completed one'}.`;
}
function niceMax(value) {
  const power = 10 ** Math.floor(Math.log10(Math.max(value, 1)));
  return [1, 2, 3, 4, 5, 6, 8, 10].map((m) => m * power).find((v) => v >= value);
}

function drawChart() {
  const box = $('chart');
  const width = box.clientWidth;
  if (!width) return;  // another page is showing
  box.querySelectorAll('svg, .empty').forEach((el) => el.remove());
  plot = null;
  const slots = buildSlots();
  const done = slots.filter((s) => s.cycle);
  if (!done.length) {
    box.append(node('p', { className: 'empty', textContent: 'No completed checks yet. Start the pinger to record the first one.' }));
    $('tip').hidden = true;
    return;
  }
  const left = 40, right = 8, top = 10, bottom = 232, height = 264;
  const root = svg('svg', { height, viewBox: `0 0 ${width} ${height}`, 'aria-hidden': 'true' });

  const gapWidth = Math.min(44, (width - left - right) / slots.length);
  const step = (width - left - right - gapWidth * (slots.length - done.length)) / done.length;
  let x = left;
  for (const slot of slots) {
    slot.width = slot.gap ? gapWidth : step;
    slot.x = x + slot.width / 2;
    x += slot.width;
    if (!slot.gap) continue;
    root.append(svg('rect', { class: 'gap-band', x: slot.x - slot.width / 2, y: top, width: slot.width, height: bottom - top }));
    if (slot.width >= 30) root.append(svg('text', { x: slot.x, y: bottom - 8, 'text-anchor': 'middle' }, 'gap'));
  }

  const yMax = niceMax(Math.max(...done.map((s) => s.cycle.alive)));
  const y = (v) => bottom - v / yMax * (bottom - top);
  const ticks = yMax % 4 === 0 ? 4 : yMax % 5 === 0 ? 5 : yMax % 3 === 0 ? 3 : Math.min(yMax, 2);
  for (let i = 0; i <= ticks; i++) {
    const v = yMax * i / ticks;
    root.append(svg('line', { class: i ? 'grid' : 'axis', x1: left, x2: width - right, y1: y(v), y2: y(v) }));
    root.append(svg('text', { x: left - 10, y: y(v) + 4, 'text-anchor': 'end' }, v));
  }

  let path = '', drawing = false;
  for (const slot of slots) {
    if (slot.gap) { drawing = false; continue; }
    path += `${drawing ? 'L' : 'M'}${slot.x} ${y(slot.cycle.alive)}`;
    drawing = true;
  }
  root.append(svg('path', { class: 'line', d: path }));
  for (const slot of done) root.append(svg('circle', { class: 'point', cx: slot.x, cy: y(slot.cycle.alive), r: step < 14 ? 3 : 5 }));

  let labelEnd = -Infinity;
  for (const slot of done) {
    const at = Math.min(Math.max(slot.x, 40), width - 40);
    if (at - 46 < labelEnd) continue;
    root.append(svg('text', { x: at, y: height - 8, 'text-anchor': 'middle' }, short.format(time(slot.cycle.started_at))));
    labelEnd = at + 46;
  }
  const line = svg('line', { class: 'cursor', y1: top, y2: bottom, visibility: 'hidden' });
  root.append(line);
  box.append(root);
  plot = { slots, line, width };
  showCursor(cursor);
}

function showCursor(index) {
  cursor = index;
  const tip = $('tip');
  const slot = plot && index !== null ? plot.slots[index] : null;
  tip.hidden = !slot;
  if (!plot) return;
  plot.line.setAttribute('visibility', slot ? 'visible' : 'hidden');
  if (!slot) return;
  plot.line.setAttribute('x1', slot.x);
  plot.line.setAttribute('x2', slot.x);
  const c = slot.cycle;
  const lines = slot.gap ? [gapText(slot)] : [
    `${c.alive} of ${c.total} alive (${percent(c.alive, c.total)})`,
    `${c.died} went down, ${c.returned} came back`];
  tip.replaceChildren(node('b', { textContent: slot.gap ? 'Gap' : stamp(c.started_at) }),
    ...lines.map((text) => node('div', { textContent: text })));
  const flip = slot.x + 12 + tip.offsetWidth > plot.width;
  tip.style.left = `${Math.max(0, flip ? slot.x - 12 - tip.offsetWidth : slot.x + 12)}px`;
}
$('chart').addEventListener('pointermove', (event) => {
  if (!plot) return;
  const x = event.clientX - $('chart').getBoundingClientRect().left;
  let best = 0;
  plot.slots.forEach((s, i) => { if (Math.abs(s.x - x) < Math.abs(plot.slots[best].x - x)) best = i; });
  if (best !== cursor) showCursor(best);
});
$('chart').addEventListener('pointerleave', () => showCursor(null));
$('chart').addEventListener('blur', () => showCursor(null));
$('chart').addEventListener('keydown', (event) => {
  const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
  if (!move || !plot) return;
  event.preventDefault();
  const end = plot.slots.length - 1;
  showCursor(cursor === null ? end : Math.min(end, Math.max(0, cursor + move)));
});
new ResizeObserver(() => { if (cycles.length) drawChart(); }).observe($('chart'));

function renderCycleTable() {
  const rows = buildSlots().reverse().map((slot) => {
    if (slot.gap) {
      return node('tr', { className: 'gap-row' }, node('td', { colSpan: 7, textContent: `Gap. ${gapText(slot)}` }));
    }
    const c = slot.cycle;
    // The oldest imported cycles stored one timestamp for both start and end.
    const length = (time(c.ended_at) - time(c.started_at)) / 1000;
    return node('tr', {}, cell(stamp(c.started_at)), cell(length ? duration(length) : 'Unknown', 'n'),
      ...[c.total, c.alive, percent(c.alive, c.total), c.died, c.returned].map((v) => cell(v, 'n')));
  });
  $('cycle-body').replaceChildren(...(rows.length ? rows
    : [node('tr', {}, node('td', { colSpan: 7, className: 'empty', textContent: 'No checks yet.' }))]));
}

/* ---------- services ---------- */

let request = 0;
async function loadServices() {
  const mine = ++request;
  const query = new URLSearchParams({ page: view.page, page_size: 25, search: view.search, state: view.state, sort: view.sort, direction: view.dir });
  let data;
  try {
    data = await api('/api/urls?' + query);
  } catch (error) {
    notify(error.message, true);
    return;
  }
  if (mine !== request) return;  // a newer search already started
  if (view.page > data.total_pages) { view.page = data.total_pages; loadServices(); return; }

  $('url-body').replaceChildren(...data.items.map(serviceRow));
  if (!data.items.length) {
    $('url-body').append(node('tr', {}, node('td', { colSpan: 6, className: 'empty',
      textContent: view.search || view.state ? 'No services match this search and state.'
        : 'No services tracked yet. Run the crawler to find some.' })));
  }
  const first = (data.page - 1) * data.page_size + 1;
  $('page-range').textContent = data.total
    ? `${first} to ${first + data.items.length - 1} of ${data.total}` : '';
  $('prev').disabled = view.page <= 1;
  $('next').disabled = view.page >= data.total_pages;
  for (const th of all('th[data-sort]')) {
    if (th.dataset.sort === view.sort) th.setAttribute('aria-sort', view.dir === 'asc' ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  }
}
function serviceRow(item) {
  // Copied, never linked: these are unvetted addresses, and an ordinary browser
  // would leak the lookup outside Tor.
  const address = node('button', { type: 'button', className: 'link address', title: 'Copy address',
    textContent: item.url.replace(/^http:\/\//, '') });
  address.addEventListener('click', () => copy(item.url, 'Address copied.'));
  const seen = item.history.filter(Boolean);
  const history = node('span', { className: 'history', role: 'img' },
    ...seen.map((result) => node('i', { className: result })));
  history.setAttribute('aria-label', `Alive at ${seen.filter((r) => r === 'alive').length} of the last ${seen.length} checks`);
  return node('tr', {}, node('td', {}, address), node('td', {}, stateLabel(item.state)), node('td', {}, history),
    cell(item.total_pings ? percent(item.alive_pings, item.total_pings) : '', 'n'),
    cell(item.last_alive ? short.format(time(item.last_alive)) : 'Never', item.last_alive ? '' : 'muted'),
    cell(day.format(time(item.first_seen))));
}
let typing;
$('search').addEventListener('input', (event) => {
  clearTimeout(typing);
  typing = setTimeout(() => { view.search = event.target.value.trim(); view.page = 1; loadServices(); }, 150);
});
$('state-filter').addEventListener('change', (event) => { view.state = event.target.value; view.page = 1; loadServices(); });
for (const th of all('th[data-sort]')) {
  th.firstElementChild.addEventListener('click', () => {
    const same = view.sort === th.dataset.sort;
    view.dir = same ? (view.dir === 'asc' ? 'desc' : 'asc') : (th.dataset.sort === 'url' ? 'asc' : 'desc');
    view.sort = th.dataset.sort;
    view.page = 1;
    loadServices();
  });
}
$('prev').addEventListener('click', () => { view.page -= 1; loadServices(); });
$('next').addEventListener('click', () => { view.page += 1; loadServices(); });

/* ---------- report ---------- */

async function loadReport() {
  const r = await api('/api/report');
  reportText = r.text;
  const hours = (h) => `at least ${h.toFixed(1)} h`;
  $('report-body').replaceChildren(...[
    ['Services tracked', r.total, '', ''],
    ['Ever alive', r.ever_alive, percent(r.ever_alive, r.total), 'Answered at least one check'],
    ['Never answered', r.total - r.ever_alive, percent(r.total - r.ever_alive, r.total), 'Has not answered any check'],
    ['Consistently alive', r.states.steady, percent(r.states.steady, r.total), 'Answered every check'],
    ['Churned', r.churned, percent(r.churned, r.total), 'Alive at one check, then missed a later one'],
    ['Alive at last check', r.current_alive, percent(r.current_alive, r.total), 'May live on after the last check'],
    ['Mean time seen alive', hours(r.spans.mean_hours), '', `First to last answer, across ${plural(r.spans.observed, 'service')}`],
    ['Longest time seen alive', hours(r.spans.max_hours), '', 'A service may have existed before and after'],
    ['Alive at only one check', r.spans.single, '', 'Too few answers to measure a time span'],
    ['Completed checks', r.completed_cycles, '', ''],
    ['Unfinished checks', r.aborted_cycles, '', 'Recorded as gaps and left out of every figure'],
  ].map(([label, value, share, note]) => node('tr', {}, cell(label), cell(value, 'n'), cell(share, 'n'), cell(note, 'muted wrap'))));
}
$('copy-report').addEventListener('click', () => copy(reportText, 'Report copied, including every check.'));

/* ---------- refresh ---------- */

async function loadData() {
  const [summary, history] = await Promise.all([api('/api/summary'), api('/api/cycles')]);
  cycles = history;
  renderSummary(summary);
  drawChart();
  renderCycleTable();
  await loadServices();
  if (currentPage() === 'report') await loadReport();
}
let lost = false;
function offline() {
  lost = true;
  notify('Lost contact with the app. This page updates again when it is running.', true);
}
async function poll() {
  clearTimeout(poll.timer);
  try {
    const next = await api('/api/status');
    const changed = !app || app.revision !== next.revision;
    if (changed) await loadData();
    app = next;  // only after a successful load, so a failed one is retried
    renderStatus(app);
    await loadActivity();
    if (lost) { lost = false; notify(''); }
  } catch (error) {
    console.error(error);
    offline();
  }
  clearTimeout(poll.timer);
  poll.timer = setTimeout(poll, app && (app.pinger.progress || app.crawler.running) ? 1000 : 2000);
}
showPage();
poll();
