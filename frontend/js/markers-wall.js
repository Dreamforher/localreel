import { exportButton } from './player-timeline.js';
import { playAppearance } from './queue.js';
import { markerFrames } from './sprites.js';
import { $, api, btn, el, notify, safe, state, time } from './ui.js';

const wall = $('#markers-wall');
const cards = $('#marker-cards');
const search = $('#marker-search');
const tag = $('#marker-tag');
const clips = $('#marker-clips');
const more = $('#marker-more');
let revision = 0;
let page = 1;
let timer;
const pageSize = 48;

document.addEventListener('directory', ({ detail }) => {
  clearTimeout(timer);
  revision++;
  wall.hidden = detail !== 'markers';
  cards.replaceChildren();
  if (wall.hidden) return;
  page = 1;
  search.value = tag.value = '';
  clips.checked = false;
  more.hidden = true;
  state.query = new URLSearchParams();
  safe(async () => {
    const rows = await api('tags?scope=all');
    $('#marker-tags').replaceChildren(...rows.map(t => new Option(t.name, t.name)));
  })();
});

function filter() {
  clearTimeout(timer);
  revision++;
  more.disabled = true;
  timer = setTimeout(safe(() => loadMarkers()), 180);
}
search.oninput = tag.oninput = clips.onchange = filter;
more.onclick = safe(() => loadMarkers(true));
document.addEventListener('change', event => {
  if (!wall.hidden && event.target.matches('#conceal,[data-pref=conceal]')) filter();
});

function card(item, groups) {
  const { video_id: id, start_sec: start, end_sec: end } = item;
  const node = el('article', '', 'marker-card');
  const open = btn('', () => playAppearance(id, start), 'marker-open');
  open.disabled = !item.is_available;
  open.setAttribute('aria-label', '播放 ' + item.title);
  const host = el('span', '', 'marker-frame');
  if (!$('#conceal').checked) {
    if (item.thumb_status === 'ready') {
      const img = el('img');
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = () => img.remove();
      img.src = '/api/videos/' + id + '/thumb?v=' + item.cover_version;
      host.append(img);
    }
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push({ host, seconds: start });
  }
  const range = time(start) + (end === null ? '' : ' – ' + time(end));
  const info = [range, item.tag_name && '#' + item.tag_name, !item.is_available && '离线'];
  open.append(host, el('strong', item.title), el('small', info.filter(Boolean).join(' · ')),
    el('small', item.root_name + ' / ' + item.filename));
  if (item.note) open.title = item.note;
  node.append(open);
  if (end !== null) {
    const copy = exportButton(item, file => notify('已导出 ' + file.filename));
    copy.disabled = !item.is_available;
    node.append(copy);
  }
  return node;
}

export async function loadMarkers(append = false, preserve = false) {
  const ticket = ++revision;
  const next = append ? page + 1 : preserve ? page : 1;
  const params = new URLSearchParams({ q: search.value, tag: tag.value, has_clip: clips.checked, page_size: pageSize });
  more.disabled = true;
  try {
    const pages = append ? [next] : Array.from({ length: next }, (_, i) => i + 1);
    const results = await Promise.all(pages.map(n => api('markers?' + params + '&page=' + n)));
    if (ticket !== revision) return;
    const total = results[0].total;
    const groups = new Map();
    if (!append) cards.replaceChildren();
    cards.append(...results.flatMap(r => r.items).map(item => card(item, groups)));
    for (const [id, targets] of groups) {
      markerFrames(id, targets).catch(() => {}); // Keep the static cover on a cache miss.
    }
    if (!total) cards.append(el('p', '没有符合条件的片段或书签', 'empty'));
    $('#count').textContent = total + ' 个标记';
    page = Math.min(next, Math.max(1, Math.ceil(total / pageSize)));
    more.hidden = total <= page * pageSize;
    return true;
  } finally {
    if (ticket === revision) more.disabled = false;
  }
}
