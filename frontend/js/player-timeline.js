import { api, btn, el, safe, time } from './ui.js';
import { timelinePreview } from './sprites.js';

export function exportButton(item, done) {
  const copy = btn('无损导出', async () => {
    copy.disabled = true;
    copy.textContent = '导出中…';
    try {
      const result = await api('markers/' + item.id + '/export', 'POST');
      await done(result);
    } finally {
      copy.disabled = false;
      copy.textContent = '无损导出';
    }
  });
  return copy;
}

export function timeline(engine, id, osd, play) {
  const key = 'bookmarks:' + id;
  let points = [];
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
  rail.onpointerdown = rail.onpointermove = event => {
    const r = seek.getBoundingClientRect();
    const tick = event.target.closest('.markers button');
    const duration = state().duration;
    const fraction = tick ? Number(tick.dataset.start) / duration :
      Math.max(0, Math.min(1, (event.clientX - r.left) / r.width));
    label.textContent = tick ? tick.ariaLabel : time(fraction * duration);
    preview.classList.toggle('marker-tip', !!tick);
    preview.style.setProperty('--seek-position', fraction * 100 + '%');
    preview.hidden = false;
    if (event.pointerType === 'mouse' || event.buttons) frames.show(fraction, duration);
  };
  rail.onpointerleave = rail.onpointercancel = () => {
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
  const markerPanel = el('section', '', 'marker-panel');
  markerPanel.hidden = true;
  const path = 'videos/' + id + '/markers';
  const editor = el('form', '', 'marker-editor');
  const downloads = el('div', '', 'bookmarks clip-files');
  const hint = el('small', '无损流复制导出，起止点自动对齐最近关键帧');
  editor.hidden = true;
  tools.append(status, actions, btn('添加时间书签', () => edit(), '', 'plus'),
    btn('保存 A-B 片段', () => end === null ? osd('请先设置 A 和 B 点') :
      edit({ start_sec: start, end_sec: end })), editor, list, hint,
    btn('查看已导出切片', () => showFiles()), downloads);

  function edit(item = {}) {
    editor.replaceChildren();
    editor.hidden = false;
    function field(name, value, numeric = false) {
      const label = el('label', name);
      const input = el('input');
      if (numeric) Object.assign(input, { type: 'number', min: '0', step: 'any' });
      input.value = value ?? '';
      label.append(input);
      editor.append(label);
      return input;
    }
    const title = field('标题', item.title);
    const from = field('开始秒', item.start_sec ?? current(), true);
    const to = field('结束秒', item.end_sec, true);
    to.placeholder = '留空为单点书签';
    const note = field('备注', item.note);
    const tag = field('标签', item.tag_name);
    title.required = from.required = true;
    const save = el('button', '保存标记');
    editor.append(save, btn('取消', () => { editor.hidden = true; }));
    editor.onsubmit = safe(async event => {
      event.preventDefault();
      if (!title.value.trim()) return osd('请填写标题');
      if (to.value && +to.value <= +from.value) return osd('结束时间须晚于开始时间');
      save.disabled = true;
      try {
        await api(item.id ? 'markers/' + item.id : path, item.id ? 'PATCH' : 'POST', {
          title: title.value, start_sec: +from.value, end_sec: to.value ? +to.value : null,
          note: note.value, tag_name: tag.value,
        });
        editor.hidden = true;
        await refresh();
        osd('已保存标记');
      } finally { save.disabled = false; }
    });
    title.focus();
  }

  async function showFiles(latest) {
    const files = await api('exports');
    downloads.replaceChildren();
    if (!files.length) downloads.append(el('small', '暂无切片'));
    for (const file of files) {
      const row = el('div', '', 'player-row');
      const link = el('a', '下载 ' + file.filename);
      link.href = file.download_url;
      link.download = file.filename;
      row.append(link, btn('删除切片', async () => {
        if (!confirm('删除切片 ' + file.filename + '？')) return;
        await api('exports/' + encodeURIComponent(file.filename), 'DELETE');
        await showFiles();
      }));
      downloads.append(row);
      if (latest === file.filename) link.focus();
    }
    downloads.scrollIntoView({ block: 'nearest' });
  }

  function renderBookmarks() {
    markers.replaceChildren();
    list.replaceChildren();
    markerPanel.hidden = !points.length;
    markerPanel.replaceChildren(el('h3', '本片片段与书签'));
    for (const item of points) {
      const { start_sec: a, end_sec: b } = item;
      const title = time(a) + (b === null ? '' : ' – ' + time(b)) + ' · ' + item.title;
      const caption = title + (item.tag_name ? ' · #' + item.tag_name : '');
      const jump = () => {
        if (enabled) setLoop('clear');
        engine.seek(a);
      };
      const duration = state().duration;
      if (duration && a < duration) {
        const tick = btn('', jump);
        tick.setAttribute('aria-label', caption);
        tick.dataset.start = a;
        tick.style.left = percent(a);
        tick.append(el('i'));
        markers.append(tick);
        if (b !== null) {
          const interval = el('span');
          interval.style.left = percent(a);
          interval.style.width = percent(Math.min(b, duration) - a);
          markers.append(interval);
        }
      }
      const entry = el('div', '', 'marker-entry');
      entry.append(btn(caption, jump, 'marker-link'));
      markerPanel.append(entry);
      const row = el('div', '', 'player-row');
      row.append(btn(title, () => {
        jump();
        // Point bookmarks seek without changing pause state. Clips start playback.
        if (b !== null) return play();
      }, 'marker-jump'));
      if (item.tag_name || item.note) row.append(el('small',
        [item.tag_name && '#' + item.tag_name, item.note].filter(Boolean).join(' · ')));
      if (b !== null) {
        const copy = exportButton(item, async result => {
          hint.textContent = result.keyframe_note;
          await showFiles(result.filename);
          osd('导出完成');
        });
        const repeat = () => {
          start = a;
          end = b;
          enabled = false;
          setLoop('toggle');
          engine.seek(a);
          return play();
        };
        row.append(btn('循环', repeat), copy);
        const exportClip = exportButton(item, file => osd('已导出 ' + file.filename));
        exportClip.setAttribute('aria-label', '无损导出 ' + item.title);
        entry.append(btn('循环', repeat), exportClip);
      }
      row.append(btn('编辑', () => edit(item)), btn('删除', async () => {
        await api('markers/' + item.id, 'DELETE');
        editor.hidden = true;
        await refresh();
      }));
      list.append(row);
    }
  }
  async function refresh() {
    points = await api(path);
    renderBookmarks();
  }
  async function load() {
    await refresh();
    let saved;
    try { saved = JSON.parse(localStorage.getItem(key)); } catch { return; }
    if (!Array.isArray(saved)) return;
    for (const a of new Set(saved)) {
      if (!Number.isFinite(a) || a < 0 || points.some(p => p.start_sec === a && p.end_sec === null)) continue;
      await api(path, 'POST', { start_sec: a, title: '书签 ' + time(a) });
    }
    localStorage.removeItem(key);
    await refresh();
  }
  const ready = safe(load)();
  const current = () => Math.round(state().currentTime * 1000) / 1000;
  async function bookmark() {
    const point = current();
    await ready;
    if (points.some(p => p.start_sec === point && p.end_sec === null)) return osd('此处已有书签');
    await api(path, 'POST', { start_sec: point, title: '书签 ' + time(point) });
    await refresh();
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
  return { rail, clock, tools, markerPanel, bookmark, setLoop, restartLoop() {
    if (enabled) engine.seek(start);
    return enabled;
  } };
}
