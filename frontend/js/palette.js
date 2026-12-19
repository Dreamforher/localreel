import { $, api, btn, dialog, el, emit, state } from './ui.js';
import { filterTag } from './organize.js';

export function palette() {
  const box = dialog('命令面板');
  box.className = 'palette';
  const input = el('input');
  input.placeholder = '搜索命令、片单、标签或影片';
  input.setAttribute('aria-label', input.placeholder);
  const results = el('div', '', 'command-results');
  box.append(input, results);
  input.focus();

  const commands = [];
  if (!$('#people').hidden) add('视图', '人物', () => $('#people').click());
  add('视图', '片段与书签', () => $('#markers').click());
  function add(type, name, run) {
    commands.push({ type, name, run });
  }
  for (const [name, id] of [
    ['扫描全部目录', 'scan'], ['打开重复影片', 'duplicates'], ['打开回收站', 'trash'],
    ['统计洞察', 'stats'], ['打开设置', 'settings'], ['切换浅色 / 暗色主题', 'theme'], ['随机播放', 'random'], ['新建片单', 'new-playlist'],
  ]) add('操作', name, () => $('#' + id).click());
  for (const [name, view] of [['全部影片', 'all'], ['我的收藏', 'favorites'], ['最近播放', 'recent']]) {
    add('视图', name, () => $('#quick [data-view=' + view + ']').click());
  }
  for (const link of document.querySelectorAll('#playlists button, #smart-playlists button')) {
    add(link.parentElement.id === 'playlists' ? '片单' : '智能片单', link.title, () => link.click());
  }

  let active = 0, timer, version = 0;
  function highlight(next) {
    const rows = results.children;
    if (!rows.length) return;
    rows[active]?.removeAttribute('aria-current');
    active = (next + rows.length) % rows.length;
    rows[active].setAttribute('aria-current', 'true');
    rows[active].scrollIntoView({ block: 'nearest' });
  }
  function append({ type, name, run }) {
    const row = btn('', () => {
      box.close();
      if (!$('#center').hidden) $('#back').click();
      return run();
    });
    row.append(el('span', name), el('small', type));
    results.append(row);
  }
  function search() {
    const ticket = ++version;
    clearTimeout(timer);
    const q = input.value.trim().toLowerCase();
    results.replaceChildren();
    commands.filter(c => (c.type + c.name).toLowerCase().includes(q)).forEach(append);
    for (const { name } of state.tags) {
      if (!('标签' + name).toLowerCase().includes(q)) continue;
      append({ type: '标签', name, run: () => {
        $('#quick [data-view=all]').click();
        filterTag(name);
      } });
    }
    highlight(0);
    if (!q) return;
    timer = setTimeout(async () => {
      try {
        const { items } = await api('videos?' + new URLSearchParams({ q, page_size: 20 }));
        if (!box.open || ticket !== version) return;
        const first = !results.childElementCount;
        for (const v of items) append({ type: '影片', name: v.filename, run: () => emit('open', v.id) });
        if (first) highlight(0);
        if (!results.childElementCount) results.textContent = '没有匹配结果';
      } catch (error) {
        if (ticket === version) results.append(error.message);
      }
    }, 120);
  }
  input.oninput = e => { if (!e.isComposing) search(); };
  input.oncompositionend = search;
  input.onkeydown = e => {
    if (e.isComposing || e.keyCode === 229) return;
    if (!['Enter', 'ArrowDown', 'ArrowUp'].includes(e.key)) return;
    e.preventDefault();
    if (e.key === 'Enter') results.children[active]?.click();
    else highlight(active + (e.key === 'ArrowDown' ? 1 : -1));
  };
  if (!state.tags.length) document.addEventListener('tags-loaded', search, { once: true });
  box.addEventListener('close', () => {
    clearTimeout(timer);
    document.removeEventListener('tags-loaded', search);
  });
  search();
}
