import { syncSelect } from './select-menu.js';
import { icon } from './icons.js';
import { $, api, btn, bytes, el, emit, safe, state, notify, time } from './ui.js';

const search = $('input[type=search]');
const sort = $('#sort');
const refineSort = $('#refine-sort');
const fav = $('#fav');
const tags = $('.tags');
let expanded = false;
const excluded = new Set();
const anyTags = new Set();
const form = $('#advanced');
const played = form.elements.played_state;


// Compare per code point to avoid context-sensitive final sigma. Keep dotless i distinct.
export function tagKey(name) {
  return Array.from(name.trim(), ch => ch === 'ı' ? ch : ch.toLowerCase().toUpperCase().toLowerCase()).join('');
}

export function stars(select) {
  for (let n = 1; n <= 5; n++) select.add(new Option(n + ' 星', n));
}
stars(form.elements.min_rating);
stars(form.elements.rating);
form.onsubmit = e => e.preventDefault();
form.onchange = ({ target }) => {
  if (!target.name && target !== fav) return;
  if (target.name === 'rating') form.elements.min_rating.value = '';
  if (target.name === 'min_rating') form.elements.rating.value = '';
  const unknown = form.elements.duration_unknown.checked;
  form.elements.min_duration.disabled = form.elements.max_duration.disabled = unknown;
  emit('filter');
};

document.addEventListener('filter', () => {
  if ((state.view === 'recent' && (played.value !== 'played' || sort.value !== 'last_played_at.desc')) ||
      (state.view === 'resume' && played.value !== 'resumable') ||
      (state.view === 'favorites' && !fav.checked)) {
    state.view = 'all';
    $('#title').textContent = '全部影片';
  }
  drawChips();
});
let seed = Date.now();
let delay;
search.oninput = () => {
  emit('clear-selection');
  clearTimeout(delay);
  delay = setTimeout(() => emit('filter'), 200);
};

const reseed = btn('换一批', () => {
  seed = Date.now();
  emit('filter', { reseed: true });
});
reseed.prepend(icon('shuffle'));
reseed.id = 'reseed';
reseed.setAttribute('aria-label', '换一批');
reseed.hidden = true;

function clearFilters() {
  clearTimeout(delay);
  form.reset();
  form.elements.min_duration.disabled = form.elements.max_duration.disabled = false;
  excluded.clear();
  anyTags.clear();
  search.value = '';
  fav.checked = false;
  $('#layer').checked = false;
  state.selected.clear();
  drawTags();
}

document.addEventListener('directory', ({ detail: view }) => {
  if (state.view === 'recent') setSort('name.asc');
  if (state.view === 'resume' || state.view === 'recent') played.value = '';
  if (state.view === 'favorites') fav.checked = false;
  if (state.view === 'smart' && view !== 'smart') {
    clearFilters();
    setSort('name.asc');
  }
  if (view !== 'all') clearFilters();
  if (view === 'smart') restoreSmart(state.smart);
  if (view === 'recent') {
    played.value = 'played';
    setSort('last_played_at.desc');
  }
  if (view === 'resume') played.value = 'resumable';
  if (view === 'favorites') fav.checked = true;
  state.view = view;
  drawChips();
});

$('#reset').onclick = () => {
  clearFilters();
  emit('filter');
};

export function drawChips() {
  for (const control of form.querySelectorAll('select')) syncSelect(control);
  const chips = $('#chips');
  chips.replaceChildren();
  function chip(text, remove) {
    const b = btn(text + ' ×', () => {
      remove();
      emit('filter');
    });
    b.title = text;
    chips.append(b);
  }
  if (search.value.trim()) chip('搜索 · ' + search.value.trim(), () => {
    clearTimeout(delay);
    search.value = '';
  });
  if ($('#layer').checked) chip('仅看当前层', () => { $('#layer').checked = false; });
  for (const input of form.elements) {
    if (!input.name && input !== fav) continue;
    const check = input.type === 'checkbox';
    if (input.disabled || !(check ? input.checked : input.value)) continue;
    const title = input.labels[0].firstChild.textContent || input.labels[0].textContent;
    const value = input.selectedOptions?.[0]?.textContent ?? input.value;
    chip(check ? title : title + ' · ' + value, () => {
      if (check) input.checked = false;
      else input.value = '';
      if (input.name === 'duration_unknown') {
        form.elements.min_duration.disabled = form.elements.max_duration.disabled = false;
      }
    });
  }
  for (const [set, prefix] of [[state.selected, '标签'], [anyTags, '任一标签'], [excluded, '排除']]) {
    for (const name of set) chip(prefix + ' · ' + name, () => {
      set.delete(name);
      drawTags();
    });
  }
  const count = chips.childElementCount;
  chips.hidden = !count;
  $('#filter-toggle span').textContent = '筛选' + (count ? ' (' + count + ')' : '');
  if (count) chips.append(btn('清空筛选', $('#reset').onclick));
}

const sortLabels = {
  'name.asc': '名称升序',
  'name.desc': '名称降序',
  'mtime.desc': '最近修改',
  'mtime.asc': '最早修改',
  'created_at.desc': '最近入库',
  'created_at.asc': '最早入库',
  'resolution.desc': '分辨率降序',
  'resolution.asc': '分辨率升序',
  'size.desc': '大小降序',
  'size.asc': '大小升序',
  'last_played_at.desc': '最近播放',
  'last_played_at.asc': '最早播放',
  'duration.asc': '时长升序',
  'duration.desc': '时长降序',
  'play_count.asc': '播放次数升序',
  'play_count.desc': '播放次数降序',
  'rating.asc': '评分升序',
  'rating.desc': '评分降序',
  'random.asc': '随机排序',
};
const prioritySorts = {
  'duration.asc': '时长：从低到高（短→长）',
  'duration.desc': '时长：从高到低（长→短）',
  'size.asc': '大小：从低到高（小→大）',
  'size.desc': '大小：从高到低（大→小）',
};
for (const [value, text] of Object.entries(prioritySorts)) {
  refineSort.add(new Option(text, value));
}
for (const [value, text] of Object.entries(sortLabels)) {
  sort.add(new Option(text, value));
  if (!(value in prioritySorts)) refineSort.add(new Option(text, value));
}

function setSort(value) {
  sort.value = refineSort.value = value;
  syncSelect(sort);
  syncSelect(refineSort);
  reseed.hidden = value !== 'random.asc';
}
setSort(sort.value);
sort.onchange = refineSort.onchange = ({ target }) => {
  setSort(target.value);
  emit('filter');
};
sort.after(reseed);

export function filterTag(name) {
  clearFilters();
  toggle(name);
}

function toggle(name, set = state.selected) {
  if (set === state.selected && anyTags.has(name)) set = anyTags;
  if (!set.delete(name)) {
    anyTags.delete(name);
    (set === excluded ? state.selected : excluded).delete(name);
    set.add(name);
  }
  drawTags();
  emit('filter');
}

export function removeTagFilter(name) {
  state.selected.delete(name);
  anyTags.delete(name);
  excluded.delete(name);
}

function drawTags() {
  const known = state.tags.map(t => t.name);
  const visible = expanded ? state.tags : state.tags.slice(0, 8);
  tags.replaceChildren();
  for (const { name, count } of visible) {
    const row = el('div', '', 'tag-pair');
    const include = btn('', () => toggle(name), '', 'hash');
    include.setAttribute('aria-label', name);
    include.append(el('span', name, 'tag-name'), el('span', count, 'item-count'));
    include.title = name;
    const exclude = btn('', () => toggle(name, excluded), '', 'minus');
    exclude.title = '排除 ' + name;
    exclude.setAttribute('aria-label', exclude.title);
    include.setAttribute('aria-pressed', state.selected.has(name) || anyTags.has(name));
    exclude.setAttribute('aria-pressed', excluded.has(name));
    row.append(include, exclude);
    tags.append(row);
  }
  if (known.length > 8) tags.append(btn(expanded ? '收起' : '展开全部 (' + known.length + ')', () => {
    expanded = !expanded;
    drawTags();
  }));
  if (!known.length) tags.append(el('small', '暂无标签'));
  const picks = $('#tag-picks');
  picks.replaceChildren();
  for (const [set, prefix] of [[state.selected, '#'], [anyTags, '任一 #'], [excluded, '−']]) {
    for (const name of set) {
      const chip = btn(prefix + ' ' + name + ' ×', () => toggle(name, set),
        set === excluded ? 'negative' : 'positive');
      chip.title = name;
      picks.append(chip);
    }
  }
  renderMatches();
}

const tagSearch = $('#tag-search');
const results = $('#tag-results');
tagSearch.oninput = () => {
  results.scrollTop = 0;
  renderMatches();
};

function renderMatches() {
  const query = tagKey(tagSearch.value);
  const rows = document.createDocumentFragment();
  const focused = results.contains(document.activeElement) ? document.activeElement.ariaLabel : null;
  let refocus;
  for (const { name, count, aliases = [] } of state.tags) {
    if (!tagKey(name).includes(query) && !aliases.some(a => tagKey(a.alias).includes(query))) continue;
    const row = el('div', '', 'tag-result');
    const title = el('span', '# ' + name, 'tag-name');
    title.title = name;
    row.append(title, el('small', count, 'item-count'));
    for (const [set, action] of [[state.selected, '包含'], [excluded, '排除']]) {
      const b = btn(action, () => toggle(name, set), set === excluded ? 'negative' : 'positive');
      b.setAttribute('aria-label', action + ' ' + name);
      b.setAttribute('aria-pressed', set.has(name) || (set === state.selected && anyTags.has(name)));
      if (focused === b.ariaLabel) refocus = b;
      row.append(b);
    }
    rows.append(row);
  }
  if (!rows.childElementCount) rows.append(el('small', query ? '未找到匹配标签' : '暂无标签'));
  results.replaceChildren(rows);
  refocus?.focus({ preventScroll: true });
}

function restoreSmart({ filters, sort }) {
  search.value = filters.q || '';
  fav.checked = !!filters.favorite_only;
  $('#layer').checked = filters.include_subfolders === false;
  for (const input of form.elements) {
    if (!input.name || !(input.name in filters)) continue;
    const value = filters[input.name];
    if (input.type === 'checkbox') input.checked = value;
    else if (input.name.endsWith('_size')) input.value = value / 1024 ** 2;
    else input.value = value === 'all' || value === 'and' ? '' : value;
  }
  form.elements.min_duration.disabled = form.elements.max_duration.disabled = !!filters.duration_unknown;
  for (const tag of filters.tags || []) state.selected.add(tag);
  for (const tag of filters.any_tags || []) anyTags.add(tag);
  for (const tag of filters.exclude_tags || []) excluded.add(tag);
  setSort(sort === 'random' ? 'random.asc' : sort.replace(/_(asc|desc)$/, '.$1'));
  drawTags();
}

export function currentQuery() {
  const scope = state.smart?.filters;
  const p = new URLSearchParams({
    include_subfolders: !$('#layer').checked,
    folder: scope?.folder ?? state.folder,
  });
  for (const tag of anyTags) p.append('any_tags', tag);
  const root = scope?.root_id ?? state.root;
  if (root !== null) p.set('root_id', root);
  emit('query', p);
  return p;
}

export function smartDefinition() {
  const p = currentQuery();
  const sort = p.get('sort');
  const filters = {};
  for (const [key, value] of p) {
    if (['sort', 'order', 'seed'].includes(key) || value === '') continue;
    if (['tags', 'any_tags', 'exclude_tags'].includes(key)) filters[key] = p.getAll(key);
    else if (['favorite_only', 'online_only', 'include_subfolders', 'match_folder', 'duration_unknown'].includes(key)) {
      filters[key] = value === 'true';
    } else if (['root_id', 'min_size', 'max_size', 'min_duration', 'max_duration', 'rating', 'min_rating'].includes(key)) {
      filters[key] = Number(value);
    } else filters[key] = value;
  }
  return { filters, sort: sort === 'random' ? sort : sort + '_' + p.get('order') };
}

document.addEventListener('query', ({ detail: p }) => {
  const [s, o] = sort.value.split('.');
  for (const [k, v] of Object.entries({
    q: search.value,
    sort: s,
    order: o,
    seed,
    favorite_only: fav.checked,
  })) {
    p.set(k, v);
  }
  for (const [key, value] of new FormData(form)) {
    if (value) p.set(key, key.endsWith('_size') ? Math.round(Number(value) * 1024 ** 2) : value);
  }
  excluded.forEach(t => p.append('exclude_tags', t));
  state.selected.forEach(t => p.append('tags', t));
});

let overviewRequest = 0;
export async function overview() {
  const ticket = ++overviewRequest;
  const [s, t, trash] = await Promise.all([api('stats'), api('tags?sort=count'), api('trash/summary')]);
  if (ticket !== overviewRequest) return;
  state.tags = t;
  emit('tags-loaded');
  drawTags();
  drawChips();
  $('#trash-count').textContent = trash.reduce((sum, r) => sum + r.count, 0);
  const stats = $('#stats');
  const size = '全库 ' + s.total + ' 部 · ' + bytes(s.bytes);
  const counts = s.folders + ' 目录 · ' + s.favorites + ' 收藏 · ' + s.played + ' 已播';
  stats.title = size + ' · ' + counts;
  stats.replaceChildren(el('div', size), el('div', counts));
}

export async function updateMeta(id, patch) {
  const result = await api('videos/' + id + '/meta', 'PATCH', patch);
  if ('is_favorite' in patch) emit('favorite', { id, value: result.is_favorite });
  if ('rating' in patch) emit('rating', { id, value: result.rating });
  emit('video-changed', { result, changes: patch });
}

function favorite(v, compact = false) {
  const b = btn('', async () => {
    b.disabled = true;
    try {
      await updateMeta(v.id, { is_favorite: !v.is_favorite });
    } finally {
      b.disabled = false;
    }
  }, 'favorite');
  b.dataset.video = v.id;
  b.update = value => {
    v.is_favorite = value;
    b.title = value ? '已收藏' : '收藏';
    b.setAttribute('aria-label', (value ? '★ ' : '☆ ') + b.title);
    b.setAttribute('aria-pressed', !!value);
    b.replaceChildren(icon('heart'));
    if (!compact) b.append(b.title);
  };
  b.update(v.is_favorite);
  return b;
}

document.addEventListener('favorite', ({ detail: { id, value } }) => {
  for (const b of document.querySelectorAll('.favorite')) {
    if (Number(b.dataset.video) === id) b.update(value);
  }
});

document.addEventListener('rating', ({ detail: { id, value } }) => {
  for (const control of document.querySelectorAll('select[data-video]')) {
    if (Number(control.dataset.video) === id) control.update(value);
  }
});

document.addEventListener('card', ({ detail: { card, frame, v } }) => {
  const inspect = () => emit('inspect', { id: v.id, card });
  const inspectButton = btn('', inspect, 'inspect-button', 'info');
  inspectButton.setAttribute('aria-label', '影片资料');
  inspectButton.title = '查看或编辑资料';
  frame.append(favorite({ ...v }, true), inspectButton);

  const info = el('div', '', 'card-info');
  const meta = el('div', '', 'meta');
  const line = el('small');
  const folder = v.folder_rel_path.split('/').pop() || v.root_name;
  line.append(el('span', bytes(v.size_bytes)));
  if (v.last_position_sec > 3) line.append(el('span', time(v.last_position_sec), 'card-position'));
  line.append(el('span', folder, 'card-root'));
  line.title = Array.from(line.children, part => part.textContent).join(' · ');
  meta.append(line);
  const title = btn('', e => {
    if (!e.detail) inspect();
  }, 'filename');
  title.append(el('span', v.filename));
  title.title = v.filename;
  info.append(title, meta);
  card.append(info);
  if (v.tags.length) {
    const group = el('div', '', 'card-tags');
    const strip = el('div', '', 'tag-strip');
    group.append(strip);
    for (const name of v.tags) {
      const tag = btn('', () => toggle(name));
      tag.append(el('span', name));
      tag.title = name;
      strip.append(tag);
    }
    meta.append(group);
    if (v.tags.length > 3) {
      const more = btn('', inspect, 'overflow-tags');
      more.append(el('span', '+' + (v.tags.length - 3)));
      more.title = v.tags.slice(3).join('、');
      group.append(more);
    }
  }
  let pending;
  card.addEventListener('contextmenu', () => clearTimeout(pending));
  card.onclick = e => {
    if (!card.contains(e.target) || e.target.closest('button:not(.filename),label') || !e.detail) return;
    clearTimeout(pending);
    if (e.detail === 1) pending = setTimeout(() => { if ($('#selection').hidden) inspect(); }, 260);
  };
  card.ondblclick = e => {
    if (!$('#selection').hidden) return;
    if (e.target.closest('button:not(.filename),label')) return;
    clearTimeout(pending);
    emit('open', v.id);
  };
});

let tagListId = 0;

// Keep focus in the text field. The manual popover stays inside its editor's
// dialog or drawer, while escaping the scroll container's clipping boundary.
function tagCombobox(editor, entry, selected, catalog, add) {
  const list = el('div', '', 'tag-options');
  list.id = 'tag-options-' + ++tagListId;
  list.popover = 'manual';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', '标签建议');
  entry.autocomplete = 'off';
  entry.setAttribute('role', 'combobox');
  entry.setAttribute('aria-autocomplete', 'list');
  entry.setAttribute('aria-controls', list.id);
  entry.setAttribute('aria-expanded', 'false');
  let composing = false;
  let active = -1;
  let listeners;
  function close() {
    listeners?.abort();
    listeners = null;
    active = -1;
    entry.setAttribute('aria-expanded', 'false');
    entry.removeAttribute('aria-activedescendant');
    if (list.matches(':popover-open')) list.hidePopover();
  }
  function position() {
    const r = entry.parentElement.getBoundingClientRect();
    if (!r.width || r.bottom <= 0 || r.top >= innerHeight) return close();
    const viewport = document.documentElement.clientWidth;
    const width = Math.min(viewport - 16, Math.max(240, r.width));
    const above = r.top - 14;
    const below = innerHeight - r.bottom - 14;
    // Prefer the space above the entry to keep frequent tags clickable below.
    const up = above >= 160 || above > below;
    Object.assign(list.style, {
      width: width + 'px',
      left: Math.max(8, Math.min(r.left, viewport - width - 8)) + 'px',
      maxHeight: Math.min(260, up ? above : below) + 'px',
      top: up ? 'auto' : r.bottom + 6 + 'px',
      bottom: up ? innerHeight - r.top + 6 + 'px' : 'auto',
    });
  }
  function show() {
    if (document.activeElement !== entry) return;
    const name = entry.value.trim();
    const query = tagKey(name);
    const used = new Set(Array.from(selected, tagKey));
    let exact = used.has(query);
    const rows = document.createDocumentFragment();
    function option(value, count) {
      const fresh = count === undefined;
      const row = el('div', '', fresh ? 'new-tag' : '');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', 'false');
      row.id = list.id + '-' + rows.childElementCount;
      row.append(el('span', fresh ? '＋ 新建并添加 "' + value + '"' : '# ' + value));
      if (!fresh) row.append(el('small', count + ' 部'));
      row.onclick = () => add(value);
      rows.append(row);
    }
    for (const tag of catalog) {
      if (tag.key === query) exact = true;
      if (!used.has(tag.key) && tag.key.includes(query)) option(tag.name, tag.count);
    }
    if (name && !exact) option(name);
    if (!rows.childElementCount) rows.append(el('small', name ? '已添加此标签' : '暂无可添加的标签'));
    active = -1;
    entry.removeAttribute('aria-activedescendant');
    list.replaceChildren(rows);
    if (!listeners) {
      listeners = new AbortController();
      const { signal } = listeners;
      window.addEventListener('resize', position, { signal });
      document.addEventListener('scroll', event => {
        if (!list.contains(event.target)) position();
      }, { capture: true, signal });
      list.showPopover();
      entry.setAttribute('aria-expanded', 'true');
    }
    list.scrollTop = 0;
    position();
  }
  list.onmousedown = event => event.preventDefault();
  editor.closest('dialog')?.addEventListener('cancel', event => {
    if (!listeners) return;
    event.preventDefault();
    close();
  }, true);
  entry.onblur = close;
  entry.onfocus = entry.oninput = show;
  entry.onclick = () => { if (!listeners) show(); };
  entry.addEventListener('compositionstart', () => { composing = true; });
  entry.addEventListener('compositionend', () => { composing = false; show(); });
  entry.onkeydown = event => {
    const key = event.key;
    if (composing || event.isComposing || event.keyCode === 229) {
      event.stopPropagation();
      return;
    }
    if (key === 'Escape' && listeners) {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (key === 'Enter') {
      event.preventDefault();
      if (active < 0) add(entry.value);
      else list.children[active].click();
    } else if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      if (!listeners) show();
      if (!list.firstElementChild.matches('[role=option]')) return;
      const rows = list.children;
      if (active >= 0) rows[active].setAttribute('aria-selected', 'false');
      if (key === 'ArrowDown') active = (active + 1) % rows.length;
      else active = active <= 0 ? rows.length - 1 : active - 1;
      const row = rows[active];
      row.setAttribute('aria-selected', 'true');
      entry.setAttribute('aria-activedescendant', row.id);
      row.scrollIntoView({ block: 'nearest' });
    }
  };
  return { list, close, refresh() { if (listeners) show(); } };
}

document.addEventListener('details', ({ detail: { d, v, editor } }) => {
  let original = new Map(v.tags.map((name, i) => [name, v.tag_ids[i]]));
  const selected = new Set(v.tags);
  const catalog = new Map(original);
  const rating = el('select');
  rating.setAttribute('aria-label', '个人评分');
  rating.add(new Option('未评分', ''));
  stars(rating);
  rating.dataset.video = v.id;
  rating.update = value => {
    v.rating = value;
    rating.value = value ?? '';
    syncSelect(rating);
  };
  rating.update(v.rating);
  rating.onchange = safe(async () => {
    rating.disabled = true;
    try {
      await updateMeta(v.id, { rating: Number(rating.value) || null });
    } finally {
      rating.value = v.rating ?? '';
      rating.disabled = false;
    }
  });
  const chips = el('div', '', 'edit-tags');
  const entry = el('input');
  entry.setAttribute('aria-label', '添加标签');
  entry.placeholder = '输入标签，回车添加';
  const suggestions = el('div', '', 'tag-suggestions');
  suggestions.setAttribute('role', 'group');
  suggestions.setAttribute('aria-label', '常用标签');
  const frequent = [];
  const combo = tagCombobox(d, entry, selected, frequent, add);
  const ready = api('tags?scope=all&sort=count').then(rows => {
    for (const t of rows) {
      if (!catalog.has(t.name)) catalog.set(t.name, t.id);
      frequent.push({ ...t, key: tagKey(t.name) });
    }
    if (selected.size) {
      const draft = [...selected];
      selected.clear();
      const known = new Map([...catalog.keys()].map(name => [tagKey(name), name]));
      for (const name of draft) selected.add(known.get(tagKey(name)) ?? name);
    }
    draw();
  });
  ready.catch(e => notify(e.message));

  const status = el('small', '', 'draft-status');
  status.setAttribute('role', 'status');
  function showDraft() {
    status.textContent = editor.dirty() ? '有未保存的修改' : '';
  }
  function draw() {
    if (editor.dirty) showDraft();
    chips.replaceChildren(
      ...Array.from(selected, t =>
        btn(t + ' ×', () => {
          selected.delete(t);
          draw();
          entry.focus({ preventScroll: true });
        })
      )
    );
    suggestions.replaceChildren();
    for (const { name } of frequent) {
      if (selected.has(name)) continue;
      const quick = btn(name, event => {
        selected.add(name);
        draw();
        if (!event.detail) (suggestions.firstElementChild ?? entry).focus();
      }, '', 'plus');
      quick.title = '添加标签「' + name + '」';
      suggestions.append(quick);
      if (suggestions.childElementCount === 12) break;
    }
    combo.refresh();
  }

  function add(value = entry.value) {
    combo.close();
    const name = value.trim();
    if (name) {
      const key = tagKey(name);
      const match = [...selected, ...catalog.keys()].find(t => tagKey(t) === key);
      selected.add(match ?? name);
    }
    entry.value = '';
    draw();
  }

  draw();

  const notes = el('textarea');
  const notesLabel = el('label', '备注');
  notesLabel.append(notes);
  notes.value = v.notes;
  notes.setAttribute('aria-label', '备注');
  editor.dirty = () => notes.value !== v.notes || !!entry.value.trim() ||
    selected.size !== original.size || [...selected].some(t => !original.has(t));
  notes.addEventListener('input', showDraft);
  entry.addEventListener('input', showDraft);
  const ratingLabel = el('label', d.classList.contains('player-info') ? '★ 评分' : '个人评分');
  ratingLabel.append(rating);
  const addTag = el('div', undefined, 'tag-entry');
  const addButton = btn('添加', () => add());
  addButton.setAttribute('aria-label', '添加标签');
  addTag.append(icon('hash'), entry, addButton);
  const score = el('div', '', 'detail-card score');
  score.setAttribute('role', 'group');
  score.setAttribute('aria-label', '收藏与评分');
  const annotations = el('div', '', 'detail-card annotations');
  d.append(score, annotations);
  score.append(
    favorite(v),
    ratingLabel,
    btn('清除评分', () => {
      if (!rating.disabled) {
        rating.value = '';
        return rating.onchange();
      }
    })
  );
  // Each click freezes its own revision. Rebase later clicks and the live
  // draft on the server response, including canonical names and remote tags.
  const queued = [];
  let saving = Promise.resolve();
  function enqueue() {
    add();
    const draft = { tags: new Set(selected), notes: notes.value };
    queued.push(draft);
    status.textContent = '正在保存…';
    const request = saving.then(() => save(draft)).catch(error => {
      status.textContent = '保存失败';
      throw error;
    });
    saving = request.catch(() => {});
    return request;
  }

  async function save(draft) {
    queued.shift();
    await ready;
    const changes = {};
    if (draft.notes !== v.notes) changes.notes = draft.notes;
    const sent = new Set([...draft.tags].map(tagKey));
    for (const [name, id] of original) {
      if (!sent.has(tagKey(name))) (changes.remove_tag_ids ??= []).push(id);
    }
    for (const name of draft.tags) {
      if (original.has(name)) continue;
      const match = [...catalog].find(([t]) => tagKey(t) === tagKey(name));
      if (match) (changes.add_tag_ids ??= []).push(match[1]);
      else (changes.add_tag_names ??= []).push(name);
    }
    if (Object.keys(changes).length) {
      const saved = await api('videos/' + v.id + '/meta', 'PATCH', changes);
      original = new Map(saved.tags.map((name, i) => [name, saved.tag_ids[i]]));
      for (const [name, id] of original) catalog.set(name, id);
      function rebase(tags) {
        const current = new Set([...tags].map(tagKey));
        const merged = new Map(saved.tags.map(name => [tagKey(name), name]));
        for (const key of sent) if (!current.has(key)) merged.delete(key);
        for (const name of tags) {
          const key = tagKey(name);
          if (!sent.has(key) && !merged.has(key)) merged.set(key, name);
        }
        for (const name of tags) if (merged.get(tagKey(name)) !== name) tags.delete(name);
        for (const name of merged.values()) tags.add(name);
      }
      for (const later of queued) {
        rebase(later.tags);
        if (later.notes === draft.notes) later.notes = saved.notes;
      }
      rebase(selected);
      if (notes.value === draft.notes) notes.value = saved.notes;
      v.notes = saved.notes;
      draw();
      emit('video-changed', { result: saved, changes });
    }
    status.textContent = editor.dirty() ? '已保存，仍有未保存的修改' : '已保存';
    notify(status.textContent);
  }

  annotations.append(
    chips,
    addTag,
    suggestions,
    combo.list,
    notesLabel,
    btn('保存标签和备注', enqueue, 'btn-primary')
  );
  if (d.classList.contains('player-info')) annotations.append(status);
});
