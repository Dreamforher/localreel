import { indexVideos, state } from './store.js';
import { $, api, btn, dialog, el, emit, notify, promptDialog, safe, time } from './ui.js';
import { icon } from './icons.js';
import { menuItem, showMenu } from './context-menu.js';
import { closeInspector } from './inspector.js';
import { playPlaylist, playSmart } from './queue.js';
import { smartDefinition } from './organize.js';
import { bindLayout, defaultView, smartLayout, syncDefaults, useLayout } from './preferences.js';

const sidebar = $('#playlists');
const view = $('#playlist-view');
let active;
let revision;
let sidebarRequest = 0;
let detailRequest = 0;

function select(list) {
  if (!closeInspector()) return;
  if (!$('#selection').hidden) $('#batch').click();
  active = list.id;
  emit('select-playlist', list);
}

function highlight() {
  for (const item of sidebar.children) {
    if (Number(item.dataset.id) === active) item.setAttribute('aria-current', 'true');
    else item.removeAttribute('aria-current');
  }
}

document.addEventListener('directory', ({ detail }) => {
  const showing = detail === 'playlist';
  if (!showing) active = null;
  detailRequest++;
  highlight();
  view.replaceChildren();
  view.hidden = !showing;
  const hideGallery = showing || detail === 'markers';
  document.querySelector('main').classList.toggle('show-playlist', hideGallery);
  if (hideGallery) {
    indexVideos([]);
    $('#cards').replaceChildren();
  }
});

async function start(list) {
  const current = await api('playlists/' + list.id + '?ids_only=true');
  if (!$('#scrim').hidden) $('.close-nav').click();
  return playPlaylist(current.ids);
}

function link(list) {
  const b = btn('', () => select(list));
  b.dataset.id = list.id;
  b.title = list.name;
  b.append(icon('list'), el('span', list.name, 'folder-name'), el('span', list.item_count, 'item-count'));
  b.oncontextmenu = event => showMenu(event, b, list.name, [[
    menuItem('play', '从头顺序连播', () => start(list), { disabled: !list.item_count }),
    menuItem('edit', '改名', () => rename(list)),
    menuItem('trash', '删除片单', () => remove(list), { danger: true }),
  ]]);
  return b;
}

export async function syncPlaylists(next) {
  if (next !== undefined && next === revision) return;
  const ticket = ++sidebarRequest;
  const [lists] = await Promise.all([api('playlists'), syncSmart()]);
  if (ticket !== sidebarRequest) return lists;
  sidebar.replaceChildren(...lists.map(link));
  highlight();
  if (active) {
    if (lists.some(list => list.id === active)) await loadPlaylist();
    else $('#quick [data-view=all]').click();
  }
  if (ticket === sidebarRequest && next !== undefined) revision = next;
  return lists;
}

function create() {
  return promptDialog({
    title: '新建片单', label: '片单名称', action: '新建',
    submit: name => api('playlists', 'POST', { name }),
  });
}

$('#new-playlist').onclick = safe(async () => {
  const created = await create();
  if (!created) return;
  await refreshAfterWrite(syncPlaylists);
  select(created);
});

async function refreshAfterWrite(sync) {
  try {
    return await sync();
  } catch (error) {
    console.warn('片单刷新失败', error);
  }
}

// Keep the prompt open on conflict, but bind its next submit to the refreshed version.
function submitEdit(list, smart, fields = {}, editing = false) {
  const path = smart ? 'smart-playlists/' : 'playlists/';
  const sync = smart ? syncSmart : syncPlaylists;
  return async name => {
    try {
      return await api(path + list.id, 'PATCH', { ...fields, name, version: list.version });
    } catch (error) {
      if (![409, 404].includes(error.status)) throw error;
      const rows = await refreshAfterWrite(sync);
      const current = rows?.find(row => row.id === list.id);
      if (error.status === 404 || (rows && !current)) {
        if (smart && state.smart?.id === list.id) $('#quick [data-view=all]').click();
        notify('片单已删除，请重新选择');
        return null;
      }
      if (!current) throw error;
      list = current;
      if (editing && state.smart?.id === current.id) {
        state.smart = current;
        $('#title').textContent = current.name;
        renderSmart();
      }
      throw Error('片单已被修改，已刷新版本。再次保存将覆盖最新修改。');
    }
  };
}

async function rename(list) {
  const result = await promptDialog({
    title: '片单改名', label: '片单名称', value: list.name, action: '保存',
    submit: submitEdit(list, false),
  });
  if (result) await refreshAfterWrite(syncPlaylists);
}

async function remove(list) {
  if (!confirm('删除片单「' + list.name + '」？影片文件和资料会保留。')) return;
  await mutate('playlists/' + list.id + '?version=' + list.version, 'DELETE');
}

async function mutate(path, method, body) {
  try {
    return await api(path, method, body);
  } finally {
    await refreshAfterWrite(syncPlaylists);
  }
}

export function addToPlaylist(video) {
  return choosePlaylist([video.id], video.filename);
}

export async function choosePlaylist(ids, title = '已选 ' + ids.length + ' 部影片') {
  const box = dialog('加入播放列表');
  box.classList.add('playlist-picker');
  const choices = el('div');
  const createButton = btn('新建并加入', async () => {
    const list = await create();
    if (list && box.open) await add(list);
  }, 'btn-primary', 'plus');
  box.append(el('strong', title), choices, createButton);
  async function add(list) {
    if (box.inert) return;
    box.inert = true;
    try {
      const result = await mutate('playlists/' + list.id + '/items', 'POST', { video_ids: [...new Set(ids)], version: list.version });
      box.close();
      notify((result.added ? '已加入「' : '已在片单「') + list.name + '」');
    } catch (error) {
      if (error.status === 409) await populate();
      throw error;
    } finally {
      box.inert = false;
    }
  }
  async function populate() {
    const lists = await api('playlists');
    choices.replaceChildren(...lists.map(list => {
      const choice = btn(list.name, () => add(list), '', 'list');
      choice.append(el('span', list.item_count, 'item-count'));
      return choice;
    }));
  }
  await populate();
}

document.addEventListener('details', ({ detail: { d, v } }) => {
  const action = btn('加入播放列表', () => addToPlaylist(v), 'add-playlist', 'list');
  const annotations = d.querySelector('.annotations');
  if (annotations) annotations.before(action);
  else d.append(action);
});

document.addEventListener('change', safe(event => {
  if (active && event.target.matches('#conceal,[data-pref=conceal]')) return loadPlaylist();
}));

export async function loadPlaylist() {
  const ticket = ++detailRequest;
  let list;
  try {
    list = await api('playlists/' + active);
  } catch (error) {
    if (ticket !== detailRequest) return;
    if (error.status === 404) return $('#quick [data-view=all]').click();
    throw error;
  }
  if (ticket !== detailRequest) return;
  indexVideos(list.items);
  const ids = list.items.map(v => v.id);
  $('#title').textContent = list.name;
  $('#count').textContent = list.available_count + ' / ' + list.item_count + ' 部在线';
  const focused = document.activeElement;
  const focusedId = focused.closest('.playlist-item')?.dataset.id;
  const actions = el('div', '', 'playlist-actions');
  const play = btn('从头顺序连播', () => playPlaylist(ids), 'btn-primary', 'play');
  play.disabled = !list.item_count;
  actions.append(play, btn('改名', () => rename(list), '', 'edit'),
    btn('删除片单', () => remove(list), 'btn-danger', 'trash'));
  view.replaceChildren(actions);
  if (!list.items.length) {
    view.append(el('p', '片单还是空的。右键影片或打开影片资料，选择「加入播放列表」。', 'empty'));
    return true;
  }
  const rows = el('ol');
  const path = 'playlists/' + list.id;
  let dragged = null;
  function focusRow(id, label) {
    const row = view.querySelector('.playlist-item[data-id="' + id + '"]');
    if (!row || active !== list.id) return;
    const same = [...row.querySelectorAll('button:enabled')].find(b => b.ariaLabel === label);
    (same || row.querySelector('button[aria-label]:enabled, button:enabled'))?.focus();
  }
  async function move(from, to, label = null) {
    if (from === to) return;
    const ids = list.items.map(v => v.id);
    ids.splice(to, 0, ...ids.splice(from, 1));
    await mutate(path + '/order', 'PUT', { video_ids: ids, version: list.version });
    focusRow(list.items[from].id, label);
  }
  const labels = { offline: '离线', removed: '根目录已移除', missing: '缺失', trashed: '回收站' };
  list.items.forEach((v, i) => {
    const row = el('li', '', 'playlist-item');
    row.dataset.id = v.id;
    row.dataset.status = v.status;
    row.draggable = true;
    row.ondragstart = event => {
      dragged = i;
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('application/x-rasbora-playlist', String(v.id));
    };
    row.ondragend = () => { dragged = null; };
    row.ondragover = event => {
      if (dragged === null || dragged === i) return;
      event.preventDefault();
      row.classList.add('drop');
    };
    row.ondragleave = e => { if (!row.contains(e.relatedTarget)) row.classList.remove('drop'); };
    row.ondrop = safe(event => {
      event.preventDefault();
      row.classList.remove('drop');
      if (dragged !== null) return move(dragged, i);
    });
    const title = btn('', () => playPlaylist(ids, i), 'playlist-title');
    title.title = v.root_name + ' / ' + v.rel_path;
    title.disabled = !v.is_available;
    const info = el('span', '', 'playlist-info');
    info.append(el('strong', v.filename), el('small', [
      labels[v.status], v.root_name, v.duration_sec && time(v.duration_sec),
    ].filter(Boolean).join(' · ')));
    const cover = el('span', '', 'playlist-cover');
    cover.append(icon('play'));
    if (v.thumb_status === 'ready' && !$('#conceal').checked) {
      const img = el('img');
      img.alt = '';
      img.loading = 'lazy';
      img.draggable = false;
      img.onerror = () => img.remove();
      img.src = '/api/videos/' + v.id + '/thumb?v=' + v.cover_version;
      cover.append(img);
    }
    title.append(cover, info);
    function arrow(label, glyph, dir) {
      const b = btn('', () => move(i, i + dir, label), '', glyph);
      b.title = label;
      b.setAttribute('aria-label', label);
      b.disabled = !list.items[i + dir];
      return b;
    }
    const remove = btn('移出片单', () =>
      mutate(path + '/items/' + v.id + '?version=' + list.version, 'DELETE'));
    row.append(el('span', i + 1), title, arrow('上移', 'up', -1), arrow('下移', 'down', 1), remove);
    rows.append(row);
  });
  view.append(rows);
  if (focusedId) focusRow(focusedId, focused.ariaLabel);
  return true;
}

const smartSidebar = $('#smart-playlists');
const smartView = $('#smart-view');
const saveSmart = $('#save-smart');
let smartRequest = 0;
let smartLists = [];

export function startupPlaylist() {
  return smartLists.find(list => 'smart:' + list.id === defaultView());
}

function selectSmart(list) {
  if (!closeInspector()) return;
  if (!$('#selection').hidden) $('#batch').click();
  emit('select-smart', list);
}

function highlightSmart() {
  for (const item of smartSidebar.children) {
    if (Number(item.dataset.id) === state.smart?.id) item.setAttribute('aria-current', 'true');
    else item.removeAttribute('aria-current');
  }
}

function renderSmart() {
  const list = state.smart;
  smartView.hidden = !list;
  saveSmart.lastChild.textContent = state.editingSmart ? '更新智能片单' : '保存为智能片单';
  highlightSmart();
  if (!list) return;
  const filters = list.filters;
  const root = state.tree.find(r => r.id === filters.root_id);
  const scope = [root?.name || (filters.root_id ? '目录 #' + filters.root_id : '全部目录'), filters.folder]
    .filter(Boolean).join(' / ');
  const summary = el('small', [state.editingSmart ? '预览修改 · 尚未保存' : '智能片单', scope,
    $('#sort').selectedOptions[0]?.textContent].join(' · '));
  const actions = el('div', '', 'playlist-actions');
  if (state.editingSmart) {
    actions.append(btn('保存修改', () => saveSmart.click(), 'btn-primary', 'check'),
      btn('取消修改', () => selectSmart(list)));
  } else {
    const layout = el('select');
    layout.id = 'smart-layout';
    layout.setAttribute('aria-label', '智能片单布局');
    layout.add(new Option('跟随全局布局', ''));
    for (const option of $('#view').options) layout.add(new Option(option.label, option.value));
    layout.value = smartLayout(list.id);
    layout.onchange = () => bindLayout(list.id, layout.value);
    const key = 'smart:' + list.id;
    actions.append(btn('从头顺序连播', () => playSmart(list), 'btn-primary', 'play'),
      layout, btn(defaultView() === key ? '取消默认视图' : '设为默认启动视图', () => {
        const select = $('#defaultViewChoice');
        select.value = defaultView() === key ? 'all' : key;
        select.dispatchEvent(new Event('change', { bubbles: true }));
      }, '', 'star'),
      btn('改名', () => renameSmart(list), '', 'edit'),
      btn('编辑条件', () => {
        state.editingSmart = true;
        renderSmart();
        const refine = $('#refine');
        refine.showPopover();
        [...refine.querySelectorAll('button:enabled, input:enabled, select:enabled, [tabindex="0"]')]
          .find(control => control.getClientRects().length)?.focus();
      }, '', 'adjust'),
      btn('删除智能片单', () => removeSmart(list), 'btn-danger', 'trash'));
  }
  smartView.replaceChildren(summary, actions);
}

document.addEventListener('directory', ({ detail }) => {
  if (detail !== 'smart') state.smart = null;
  useLayout(state.smart?.id);
  state.editingSmart = false;
  renderSmart();
});

document.addEventListener('change', event => {
  if (event.target.id === 'defaultViewChoice') renderSmart();
});

document.addEventListener('filter', ({ detail }) => {
  if (!state.smart || detail?.reseed) return;
  state.editingSmart = true;
  renderSmart();
});

function smartLink(list) {
  const b = btn('', () => selectSmart(list));
  b.dataset.id = list.id;
  b.title = list.name;
  b.append(icon('adjust'), el('span', list.name, 'folder-name'), el('span', list.match_count, 'item-count'));
  b.oncontextmenu = event => showMenu(event, b, list.name, [[
    menuItem('play', '从头顺序连播', () => playSmart(list)),
    menuItem('shuffle', '随机播放', () => playSmart(list, true)),
    menuItem('edit', '改名', () => renameSmart(list)),
    menuItem('trash', '删除智能片单', () => removeSmart(list), { danger: true }),
  ]]);
  return b;
}

export async function syncSmart() {
  const ticket = ++smartRequest;
  const lists = await api('smart-playlists');
  if (ticket !== smartRequest) return lists;
  smartLists = lists;
  syncDefaults(lists);
  $('#smart-group').hidden = !lists.length;
  smartSidebar.replaceChildren(...lists.map(smartLink));
  highlightSmart();
  if (!state.smart) return lists;
  const current = lists.find(row => row.id === state.smart.id);
  if (!current) $('#quick [data-view=all]').click();
  else if (!state.editingSmart && current.version !== state.smart.version) emit('select-smart', current);
  return lists;
}

async function removeSmart(list) {
  if (!confirm('删除智能片单「' + list.name + '」？只删除筛选配置，保留所有影片。')) return;
  try {
    await api('smart-playlists/' + list.id + '?version=' + list.version, 'DELETE');
    bindLayout(list.id, '');
    if (state.smart?.id === list.id) $('#quick [data-view=all]').click();
  } finally {
    await refreshAfterWrite(syncSmart);
  }
}

async function renameSmart(list) {
  const result = await promptDialog({
    title: '智能片单改名', label: '片单名称', value: list.name, action: '保存',
    submit: submitEdit(list, true),
  });
  if (result) await refreshAfterWrite(syncSmart);
}

saveSmart.onclick = safe(async () => {
  const editing = state.editingSmart ? state.smart : null;
  const definition = smartDefinition();
  $('#refine').hidePopover();
  const result = await promptDialog({
    title: editing ? '更新智能片单' : '保存为智能片单', label: '片单名称', value: editing?.name, action: '保存',
    submit: editing
      ? submitEdit(editing, true, definition, true)
      : name => api('smart-playlists', 'POST', { ...definition, name }),
  });
  if (!result) return;
  selectSmart(result);
  await refreshAfterWrite(syncSmart);
});
