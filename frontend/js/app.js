import './insights.js';
import { canPatch, indexVideos } from './store.js';
import { installMenus } from './select-menu.js';
import { icon } from './icons.js';
import { currentQuery, overview, drawChips } from './organize.js';
import { selectLoaded } from './batch.js';
import { palette } from './palette.js';
import { playbackActive } from './player.js';
import './queue.js';
import { loadPlaylist, startupPlaylist, syncPlaylists, syncSmart } from './playlists.js';
import { defaultView } from './preferences.js';
import { loadMarkers } from './markers-wall.js';
import { folderDropTarget } from './sidebar.js';
import './network.js';
import { chooseFirstRoot } from './settings.js';
import { closeInspector } from './inspector.js';
import { folderMenu, hostPath } from './library-menus.js';
import { $, api, btn, el, emit, safe, state } from './ui.js';

let page = 1;
let request = 0;
let treeRequest = 0;
const snapshots = new WeakMap();
let lastSeen;
let lastStatus; // Revisions actually rendered, independent of status polling.
let refreshing = false;
let lastListSync = 0;
const MEDIA_INTERVAL = 10000;
let pollTimer = null;
let polling = false;
let pollFailures = 0;
const expanded = new Set();
const createdFolders = new Set();
let showingEmptySelection = false;

document.addEventListener('folder-created', ({ detail: { rid, path } }) => {
  let parent = '';
  for (const part of path.split('/')) {
    expanded.add(rid + '/' + parent);
    parent = parent ? parent + '/' + part : part;
    createdFolders.add(rid + '/' + parent);
  }
});

function select(root, path, name, view = 'all', currentLayer = false) {
  page = 1;
  emit('clear-selection');
  emit('directory', view);
  if (view !== 'smart') {
    $('#layer').checked = currentLayer;
    drawChips();
  }
  const pruneEmpty = showingEmptySelection && (root !== state.root || path !== state.folder);
  state.root = root;
  state.folder = path;
  $('#title').textContent = name;
  setDrawer(false);
  // A selected empty folder and its ancestors are visible only until we leave it.
  if (pruneEmpty) renderTree();
  $('#layer-label').hidden = !root;
  for (const item of document.querySelectorAll('#quick button, #markers, #tree [data-folder]')) {
    const active = root ? item.dataset.folder === root + '/' + path : item.dataset.view === view;
    if (active) item.setAttribute('aria-current', 'true');
    else item.removeAttribute('aria-current');
  }
  safe(list)();
}

$('#markers').onclick = () => {
  if (!closeInspector()) return;
  if (!$('#selection').hidden) $('#batch').click();
  select(null, '', '片段与书签', 'markers');
  window.scrollTo(0, 0);
};

document.addEventListener('select-smart', ({ detail }) => {
  state.smart = detail;
  select(null, '', detail.name, 'smart');
  window.scrollTo(0, 0);
});

document.addEventListener('select-playlist', ({ detail }) => {
  select(null, '', detail.name, 'playlist');
  window.scrollTo(0, 0);
});

function renderTree() {
  showingEmptySelection = false;
  if (state.view !== 'markers') $('#markers').removeAttribute('aria-current');
  const tree = $('#tree');
  const totalCount = state.tree.reduce((n, r) => n + r.count, 0);
  function destination(text, active, action) {
    const item = btn(text, action);
    item.setAttribute('aria-label', text);
    if (active) item.setAttribute('aria-current', 'true');
    return item;
  }
  $('#layer-label').hidden = !state.root;
  $('#quick').replaceChildren(...Object.entries(quickViews).map(([view, name]) => {
    const item = destination(view === 'all' ? name + ' · ' + totalCount : name,
      !state.root && state.view === view, () => select(null, '', name, view));
    item.dataset.view = view;
    item.prepend(icon({ all: 'grid', resume: 'resume', recent: 'clock', favorites: 'heart' }[view]));
    return item;
  }));
  tree.replaceChildren();

  function branch(node, root, parent) {
    const line = el('div', undefined, 'tree-row');
    const key = root.id + '/' + node.path;
    const children = node.children.filter(child => {
      if (child.count > 0 || createdFolders.has(root.id + '/' + child.path)) return true;
      const selected = root.id === state.root &&
        (state.folder === child.path || state.folder.startsWith(child.path + '/'));
      if (selected) showingEmptySelection = true;
      return selected;
    });
    let kids, toggle;
    function showChildren(open) {
      toggle.setAttribute('aria-expanded', String(open));
      toggle.setAttribute('aria-label', (open ? '收起 ' : '展开 ') + node.name);
      if (open) {
        expanded.add(key);
        kids = el('div', undefined, 'children');
        line.after(kids);
        children.forEach(c => branch(c, root, kids));
      } else {
        expanded.delete(key);
        kids?.remove();
        kids = null;
      }
    }
    const toggleChildren = () => showChildren(!kids);
    if (children.length) {
      toggle = btn('', toggleChildren, 'disclosure');
      toggle.append($('#disclosure-icon').content.cloneNode(true));
      line.append(toggle);
    } else {
      line.append(el('span', '', 'disclosure'));
    }
    const open = (layer = false) => select(root.id, node.path, node.name, 'all', layer);
    const item = destination(
      node.name + ' · ' + node.count + (root.is_available ? '' : ' · 离线'),
      state.root === root.id && state.folder === node.path,
      () => open()
    );
    line.oncontextmenu = event => folderMenu(event, item, root, node, {
      open, toggleChildren: children.length ? toggleChildren : null, expanded: expanded.has(key),
      closeDrawer: () => setDrawer(false),
    });
    item.dataset.folder = key;
    if (toggle) {
      let mouse = false;
      item.onpointerdown = e => { mouse = e.pointerType === 'mouse' && e.button === 0; };
      item.onpointercancel = item.ondragstart = () => { mouse = false; };
      item.ondblclick = () => { if (mouse) toggleChildren(); };
    }
    item.title = hostPath(root.basePath || root.name, node.path);
    item.replaceChildren(icon(node === root ? 'drive' : 'folder'), el('span', node.name, 'folder-name'));
    if (!root.is_available) {
      line.classList.add('offline');
      item.append(el('span', '离线', 'offline-label'));
    }
    item.append(el('span', node.count, 'item-count'));
    line.append(item);
    parent.append(line);
    if (toggle) showChildren(expanded.has(key));
    folderDropTarget(line, root, node, () => {
      if (toggle && !kids) showChildren(true);
    });
  }

  state.tree.forEach(r => branch(r, r, tree));
}

function makeCard(v) {
  const card = el('article');
  card.dataset.id = v.id;
  snapshots.set(card, [state.view, v]);
  if (v.is_available) card.dataset.online = 'true';
  const frame = el('div', '', 'cover-frame');
  card.append(frame);
  emit('card', { card, frame, v });
  return card;
}

document.addEventListener('video-changed', safe(async ({ detail: { result, changes } }) => {
  const { before, after, ...video } = result;
  // Only acknowledge our own write. A concurrent structural edit needs a full sync.
  if (refreshing || $('#more').disabled || !before || lastStatus?.structural !== before.structural ||
      !canPatch(changes)) return refresh();
  const card = $('#cards article[data-id="' + video.id + '"]');
  if (card && state.videos.has(video.id)) {
    state.videos.set(video.id, video);
    card.replaceWith(makeCard(video));
    emit('listed');
  }
  state.nextCursor = null;
  lastStatus.structural = after.structural;
  if (lastStatus.revision === before.revision) lastStatus.revision = after.revision;
  await Promise.all([overview(), syncSmart()]);
}));

// Keep the previous cards intact for failed requests and snapshot reconciliation.
let skeletonTimer;
function delaySkeleton() {
  const cards = $('#cards');
  skeletonTimer = setTimeout(() => {
    const placeholders = el('div', '', 'gallery-skeleton');
    placeholders.setAttribute('aria-hidden', 'true');
    for (let i = 0; i < 12; i++) {
      const card = el('div', '', 'skeleton-card');
      card.append(el('div', '', 'skeleton-cover'), el('div', '', 'skeleton-info'));
      placeholders.append(card);
    }
    cards.setAttribute('aria-busy', 'true');
    cards.prepend(placeholders);
  }, 180);
}

function clearSkeleton() {
  if (!skeletonTimer) return;
  clearTimeout(skeletonTimer);
  skeletonTimer = null;
  $('#cards .gallery-skeleton')?.remove();
  $('#cards').removeAttribute('aria-busy');
}

async function list(append = false, preserve = false, background = false) {
  const ticket = ++request;
  // A refresh preserves the current query and its delay, including the initial poll.
  if (!preserve || state.view === 'playlist') clearSkeleton();
  if (state.view === 'playlist') return loadPlaylist();
  if (state.view === 'markers') return loadMarkers(false, preserve);
  const p = state.query = currentQuery();
  const smart = state.smart && !state.editingSmart;
  const endpoint = smart ? 'smart-playlists/' + state.smart.id + '/videos?seed=' + p.get('seed') : 'videos?' + p;
  const cards = $('#cards');
  const more = $('#more');
  const size = Number(localStorage.getItem('pageSize'));
  const pageSize = [24, 48, 96].includes(size) ? size : 48;
  if (append) page++;
  else if (!preserve) page = 1;
  const pages = append ? [page] : Array.from({ length: page }, (_, i) => i + 1);
  more.disabled = true;
  if (!append && !preserve) delaySkeleton();

  try {
    const batches = await Promise.all(pages.map(async n => {
      const sizeKey = smart || !size ? 'page_size' : 'limit';
      const url = endpoint + '&page=' + n + '&' + sizeKey + '=' + pageSize;
      if (append && state.nextCursor) {
        try {
          return await api(url + '&cursor=' + encodeURIComponent(state.nextCursor));
        } catch (error) {
          // A background cover or remote edit invalidated the version. Use
          // the page API until the next poll reconciles the visible records.
          if (error.status !== 409) throw error;
        }
      }
      return api(url);
    }));
    if (ticket !== request || (background && playbackActive)) return;
    clearSkeleton();
    state.nextCursor = batches.at(-1).next_cursor;
    const total = batches[0].total;
    page = Math.min(page, Math.max(1, Math.ceil(total / pageSize)));
    if (!append && !preserve) cards.replaceChildren();
    const previous = new Map(Array.from(cards.children, card => [card.dataset.id, card]));
    const nextCards = [];
    const seen = new Set(append ? previous.keys() : []);
    const loaded = [];
    for (const v of batches.flatMap(b => b.items)) {
      const id = String(v.id);
      if (seen.has(id)) continue;
      seen.add(id);
      loaded.push(v);
      const snapshot = [state.view, v];
      let card = previous.get(id);
      if (!card || JSON.stringify(snapshots.get(card)) !== JSON.stringify(snapshot)) {
        card = makeCard(v);
      }
      nextCards.push(card);
    }
    indexVideos(loaded, append);
    if (append) {
      cards.append(...nextCards);
    } else {
      const retained = new Set(nextCards);
      for (const old of previous.values()) if (!retained.has(old)) old.remove();
      let cursor = cards.firstElementChild;
      for (const card of nextCards) {
        if (card !== cursor) cards.insertBefore(card, cursor);
        cursor = card.nextElementSibling;
      }
    }
    emit('listed');
    if (!total) {
      const empty = el('div', state.tree.length ? '没有符合条件的影片' : '还没有影片目录', 'empty');
      if (!state.tree.length) empty.append(btn('选择第一个主机影片文件夹', chooseFirstRoot, 'btn-primary'));
      cards.append(empty);
    }
    $('#count').textContent = total + ' 部影片';
    more.hidden = total <= page * pageSize;
    return true;
  } catch (error) {
    if (ticket !== request) return;
    page = Math.max(1, Math.ceil(cards.querySelectorAll('article').length / pageSize));
    throw error;
  } finally {
    if (ticket === request) {
      clearSkeleton();
      more.disabled = false;
    }
  }
}

function revisions(status) {
  return { structural: status.structural_revision ?? status.revision, revision: status.revision };
}

async function refresh(polled) {
  const ticket = ++treeRequest;
  refreshing = true;
  try {
    // Snapshot before reading the tree so concurrent edits remain visible to the next poll.
    const status = polled || await api('scan/status');
    if (ticket !== treeRequest || (polled && playbackActive)) return;
    if (await renderLibrary(ticket, !!polled) && ticket === treeRequest) {
      lastStatus = revisions(status);
      lastListSync = Date.now();
    }
  } finally {
    if (ticket === treeRequest) refreshing = false;
  }
}

const quickViews = { all: '全部影片', resume: '继续观看', recent: '最近播放', favorites: '我的收藏' };

function restoreStartup() {
  const key = defaultView();
  const smart = startupPlaylist();
  if (smart) state.smart = smart;
  else if (!['recent', 'favorites'].includes(key)) return;
  emit('directory', smart ? 'smart' : key);
  $('#title').textContent = smart?.name || quickViews[key];
}

async function renderLibrary(ticket, background) {
  // Tree paths are relative, even on root nodes. Resolve host paths for the tooltips.
  const [roots, records] = await Promise.all([api('folders/tree'), api('roots')]);
  if (ticket !== treeRequest || (background && playbackActive)) return;
  const paths = new Map(records.map(r => [r.id, r.path]));
  for (const root of roots) root.basePath = paths.get(root.id);
  state.tree = roots;
  if (!request) restoreStartup();
  let current = roots.find(r => r.id === state.root);
  if (state.folder) {
    for (const part of state.folder.split('/')) current = current?.children.find(n => n.name === part);
  }
  if (current) {
    $('#title').textContent = current.name;
  } else if (state.root) {
    emit('clear-selection');
    emit('directory', 'all');
    state.root = null;
    state.folder = '';
    page = 1;
    $('#title').textContent = '全部影片';
  }
  renderTree();
  emit('roots-changed');
  // A fast navigation may supersede the list, but still needs tags and counts.
  const [listed] = await Promise.all([list(false, true, background), overview()]);
  if (!listed || ticket !== treeRequest) return;
  await syncSmart();
  return true;
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const ticket = treeRequest;
    const status = await api('scan/status');
    emit('status', status);

    const { structural, revision } = revisions(status);
    const scans = JSON.stringify(status.last_scan);
    const previous = lastSeen;
    lastSeen = { structural, revision, scans, scanning: status.scanning.length, pending: status.pending };
    if (previous?.structural === structural &&
        (previous.scans !== scans || (previous.scanning && !status.scanning.length))) {
      emit('roots-changed');
    }
    if (!playbackActive && !refreshing && ticket === treeRequest) {
      await syncPlaylists(status.playlist_revision);
      if (playbackActive || ticket !== treeRequest) return;
      if (lastStatus?.structural !== structural) {
        await refresh(status);
      } else if (revision !== lastStatus.revision &&
                 (Date.now() - lastListSync >= MEDIA_INTERVAL || (previous?.pending && !status.pending))) {
        // Flush the last burst as soon as the media worker drains.
        if (await list(false, true, true) && ticket === treeRequest) {
          await syncSmart();
          lastStatus.revision = revision;
          lastListSync = Date.now();
        }
      }
    }
    pollFailures = 0;
  } catch (error) {
    pollFailures++;
    if (pollFailures === 1) {
      emit('sync-failed');
    }
  } finally {
    polling = false;
    schedulePoll();
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  if (document.hidden) return;
  const delay = pollFailures ? Math.min(15000, 2000 * 2 ** Math.min(pollFailures, 3)) : 2000;
  pollTimer = setTimeout(poll, delay);
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearTimeout(pollTimer);
  } else {
    pollFailures = 0;
    poll();
  }
});

document.addEventListener('poll', poll);
$('#scan').onclick = safe(async () => {
  await api('scan', 'POST', {});
  await poll();
});
const narrow = matchMedia('(max-width: 767px)');
const tight = matchMedia('(max-width: 1099px)');
function placeLayerSwitch() {
  if (tight.matches) $('#tree').before($('#layer-label'));
  else $('#count').after($('#layer-label'));
}
tight.addEventListener('change', placeLayerSwitch);
placeLayerSwitch();
const nav = $('#nav');
const scrim = $('#scrim');
const closeNav = $('.close-nav');
const directories = $('#directories');
closeNav.onclick = () => setDrawer(false);

function setDrawer(open) {
  const wasOpen = !scrim.hidden;
  scrim.hidden = !open;
  document.body.classList.toggle('drawer-open', open);
  $('header').inert = $('main').inert = $('.mobile-tabs').inert = $('#inspector').inert = open;
  nav.setAttribute('aria-expanded', String(!document.body.classList.contains('sidebar-collapsed')));
  directories.setAttribute('aria-expanded', String(open));
  if (open) closeNav.focus();
  else if (wasOpen) (narrow.matches ? directories : nav).focus({ preventScroll: true });
}
nav.onclick = () => {
  document.body.classList.toggle('sidebar-collapsed');
  setDrawer(false);
};
directories.onclick = () => setDrawer(true);
$('#home').onclick = () => {
  setDrawer(false);
  closeInspector();
};
scrim.onclick = () => setDrawer(false);
document.addEventListener('keydown', e => {
  if (e.isComposing || e.defaultPrevented || $('dialog[open]')) return;
  const command = e.ctrlKey || e.metaKey;
  if (command && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    $('[popover=""]:popover-open')?.hidePopover();
    setDrawer(false);
    palette();
    return;
  }
  if (e.key === 'Escape') {
    if ($('[popover=""]:popover-open')) return;
    if (!scrim.hidden) setDrawer(false);
    else if (!$('#center').hidden) $('#back').click();
    else if (!$('#selection').hidden) $('#batch').click();
    else closeInspector();
    return;
  }
  if (!scrim.hidden || !$('#center').hidden || e.target.closest('input,textarea,select,[contenteditable]')) return;
  if (command && e.key.toLowerCase() === 'a' && $('#cards').offsetWidth && !$(':popover-open:not(#toast)')) {
    e.preventDefault();
    selectLoaded();
  }
  if (e.key === '/') {
    e.preventDefault();
    $('[popover=""]:popover-open')?.hidePopover();
    $('input[type=search]').focus();
  }
});
narrow.addEventListener('change', () => setDrawer(false));
setDrawer(false);

// Anchor non-modal popovers to the current control, including after a resize.
function place(panel) {
  const trigger = [...document.querySelectorAll('[popovertarget="' + panel.id + '"]')]
    .find(button => button.offsetWidth && !panel.contains(button));
  if (!trigger) return;
  const rect = trigger.getBoundingClientRect();
  const top = Math.max(6, Math.min(innerHeight / 2, rect.bottom + 6));
  panel.style.setProperty('--anchor-right', Math.max(8, innerWidth - rect.right) + 'px');
  panel.style.setProperty('--anchor-top', top + 'px');
}
for (const panel of document.querySelectorAll('[popover=""]')) {
  panel.addEventListener('beforetoggle', e => {
    if (e.newState === 'open') place(panel);
  });
}
window.addEventListener('resize', () => {
  document.querySelectorAll('[popover=""]:popover-open').forEach(place);
});
$('#layer').onchange = () => emit('filter');
$('#refresh').onclick = safe(() => refresh());
$('#mobile-tools').prepend(btn('刷新列表', () => refresh(), '', 'refresh'));
$('#more').onclick = safe(() => list(true));

document.addEventListener('refresh', safe(() => refresh()));
document.addEventListener('filter', safe(() => {
  if (state.view === 'playlist' || state.view === 'markers') {
    emit('directory', 'all');
    $('#title').textContent = '全部影片';
  }
  renderTree();
  return list();
}));
installMenus();
delaySkeleton();
poll().finally(() => {
  if (!request) clearSkeleton();
});
