import { btn, el, time } from './ui.js';
import { timelinePreview } from './sprites.js';

export function timeline(engine, id, osd) {
  const key = 'bookmarks:' + id;
  let points = [];
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if (Array.isArray(saved)) points = saved.filter(n => Number.isFinite(n) && n >= 0);
  } catch { /* Discard an invalid local bookmark list. */ }
  const state = engine.getState;
  const rail = el('div', '', 'seek-rail');
  const buffered = el('div', '', 'buffered');
  const progress = el('div', '', 'elapsed');
  const loop = el('div', '', 'loop-region');
  const markers = el('div', '', 'markers');
  const preview = el('span', '', 'time-preview');
  const label = el('span');
  preview.append(label);
  const frames = timelinePreview(id, preview);
  preview.hidden = true;
  const seek = el('input');
  seek.type = 'range';
  seek.setAttribute('aria-label', '播放进度');
  seek.min = seek.value = 0;
  seek.step = 'any';
  seek.oninput = () => engine.seek(Number(seek.value));
  seek.onpointerdown = seek.onpointermove = event => {
    const r = seek.getBoundingClientRect();
    const fraction = Math.max(0, Math.min(1, (event.clientX - r.left) / r.width));
    const duration = state().duration;
    label.textContent = time(fraction * duration);
    preview.style.setProperty('--seek-position', fraction * 100 + '%');
    preview.hidden = false;
    if (event.pointerType === 'mouse' || event.buttons) frames.show(fraction, duration);
  };
  seek.onpointerleave = seek.onpointercancel = () => {
    preview.hidden = true;
    frames.clear();
  };
  rail.append(buffered, progress, loop, markers, preview, seek);
  const clock = el('span', '', 'player-time');
  const percent = seconds => (100 * seconds / (state().duration || 1)) + '%';
  function drawBuffer() {
    const { buffered: ranges } = state();
    buffered.replaceChildren();
    for (const { start, end } of ranges) {
      const range = el('i');
      range.style.left = percent(start);
      range.style.width = percent(end - start);
      buffered.append(range);
    }
  }
  const tools = el('div', '', 'loop-tools');
  const status = el('small', 'A-B 片段循环');
  let start = null;
  let end = null;
  let enabled = false;
  function setLoop(action) {
    const now = state().currentTime;
    if (action === 'a') { start = now; end = null; enabled = false; }
    if (action === 'b') {
      if (start === null || now <= start) return osd('请先在更早的位置设 A 点');
      end = now;
      enabled = true;
    }
    if (action === 'clear') { start = end = null; enabled = false; }
    if (action === 'toggle') {
      if (end === null) return osd('请先设置 A 和 B 点');
      enabled = !enabled;
    }
    status.textContent = start === null ? 'A-B 片段循环' :
      'A ' + time(start) + (end === null ? ' · 等待 B 点' : ' – B ' + time(end) + (enabled ? ' · 循环中' : ' · 已停用'));
    loop.hidden = !enabled;
    loop.style.left = percent(start);
    loop.style.width = percent(end - start);
    if (enabled && (now < start || now >= end)) engine.seek(start);
    osd(action === 'clear' ? '已清除 A-B 循环' : status.textContent);
  }
  const actions = el('div', '', 'player-row');
  actions.append(btn('设 A 点', () => setLoop('a')), btn('设 B 点', () => setLoop('b')),
    btn('开关循环', () => setLoop('toggle')), btn('清除', () => setLoop('clear')));
  const list = el('div', '', 'bookmarks');
  tools.append(status, actions, btn('添加时间书签', bookmark, '', 'plus'), list);
  function renderBookmarks() {
    markers.replaceChildren();
    list.replaceChildren();
    for (const point of points) {
      const dot = el('i');
      dot.style.left = percent(point);
      markers.append(dot);
      const row = el('div', '', 'player-row');
      row.append(btn('跳转 ' + time(point), () => engine.seek(point)), btn('删除', () => {
        points.splice(points.indexOf(point), 1);
        persist();
      }));
      list.append(row);
    }
  }
  function persist() {
    localStorage.setItem(key, JSON.stringify(points));
    renderBookmarks();
  }
  function bookmark() {
    const point = Math.round(state().currentTime * 1000) / 1000;
    if (points.includes(point)) return osd('此处已有书签');
    points.push(point);
    points.sort((a, b) => a - b);
    persist();
    osd('已添加书签 · ' + time(point));
  }
  function update() {
    const { duration, currentTime, seeking, paused } = state();
    if (enabled && !paused && !seeking && currentTime >= end) engine.seek(start);
    seek.disabled = !duration;
    seek.max = duration || 1;
    if (!seek.matches(':active')) seek.value = currentTime;
    progress.style.width = percent(currentTime);
    clock.textContent = time(currentTime) + ' / ' + time(duration);
    seek.setAttribute('aria-valuetext', clock.textContent);
  }
  engine.on('durationchange', () => { renderBookmarks(); update(); drawBuffer(); });
  engine.on('progress', drawBuffer);
  engine.on('timeupdate', update);
  engine.on('seeking', update);
  update();
  return { rail, clock, tools, bookmark, setLoop, restartLoop() {
    if (enabled) engine.seek(start);
    return enabled;
  } };
}
