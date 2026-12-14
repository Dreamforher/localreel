import { state } from './store.js';
import { choosePlaylist } from './playlists.js';
import { icon } from './icons.js';
import { $, api, btn, change, dialog, el, field, notify, safe } from './ui.js';
import { removeTagFilter, stars, tagKey } from './organize.js';

function options(label, choices) {
  const control = el('select');
  control.setAttribute('aria-label', label);
  for (const [text, value] of choices) control.add(new Option(text, value));
  return control;
}

$('#manage').onclick = safe(async () => {
  const box = dialog('标签管理');
  box.className = 'tag-manager';
  const form = el('form', undefined, 'add-tag');
  const input = el('input');
  input.placeholder = '新建标签';
  input.setAttribute('aria-label', input.placeholder);
  const add = el('button', '添加标签', 'btn-primary');
  form.append(input, add);
  const order = options('标签排序', [['按频次', 'count'], ['按名称', 'name']]);
  const rows = el('section');
  box.append(form, order, el('small', '统计全部关联，含离线、已移除根目录、缺失和回收站影片。'), rows);
  input.focus();
  form.onsubmit = safe(async event => {
    event.preventDefault();
    if (add.disabled) return;
    input.readOnly = add.disabled = true;
    try {
      await api('tags', 'POST', { name: input.value });
      input.value = '';
      change();
      await load();
    } finally {
      input.readOnly = add.disabled = false;
      input.focus();
    }
  });

  async function remove(tag) {
    const path = 'tags/' + tag.id;
    const plan = await api(path + '/impact');
    if (!box.open || !confirm('删除标签「' + plan.source.name + '」？将移除 ' + plan.count +
      ' 部影片的标签关联，含离线、已移除根目录、缺失和回收站影片。影片文件将保留。')) return;
    const result = await api(path + '?' + new URLSearchParams({ baseline: plan.baseline }), 'DELETE');
    removeTagFilter(result.deleted.name);
    change();
    await load();
  }

  let request = 0;
  async function load() {
    const ticket = ++request;
    const tags = await api('tags?scope=all&sort=' + order.value);
    if (ticket !== request || !box.open) return;
    rows.replaceChildren();
    if (!tags.length) rows.append(el('p', '暂无标签'));
    for (const tag of tags) {
      const row = el('div', undefined, 'row');
      row.append(el('strong', tag.name + ' · ' + tag.count + ' 部'),
        btn('改名或合并', () => edit(tag, tags)),
        btn('删除', () => remove(tag), 'btn-danger'));
      rows.append(row);
    }
  }

  function edit(tag, tags) {
    const editor = dialog('编辑标签 · ' + tag.name);
    const [label, name] = field('新名称', tag.name);
    const target = options('合并目标', [
      ['按新名称改名或合并', ''],
      ...tags.filter(t => t.id !== tag.id).map(t => ['合并到 ' + t.name, t.id]),
    ]);
    target.onchange = () => { name.disabled = !!target.value; };
    editor.append(label, target, btn('预览影响', async () => {
      const operation = target.value ? { target_id: Number(target.value) } : { name: name.value.trim() };
      const path = 'tags/' + tag.id;
      const plan = await api(path + '/impact?' + new URLSearchParams(operation));
      const message = plan.target
        ? '合并到「' + plan.target.name + '」（原有 ' + plan.target.count + ' 部，去重后 ' + plan.merged_count + ' 部）'
        : '改名为「' + plan.name + '」';
      if (!confirm('将「' + plan.source.name + '」' + message + '，影响 ' + plan.count +
        ' 部影片，含离线、已移除根目录、缺失和回收站关联。确认执行？')) return;
      const body = { ...operation, baseline: plan.baseline };
      if (operation.target_id) await api('tags/merge', 'POST', { source_id: tag.id, ...body });
      else await api(path, 'PATCH', body);
      editor.close();
      change();
      await load();
    }));
  }
  order.onchange = safe(load);
  await load();
});

const chosen = state.batch;
const bar = $('#selection');
const counter = el('strong');
counter.setAttribute('aria-live', 'polite');
const apply = btn('批量整理', editBatch, 'btn-primary');
const join = btn('加入片单', () => {
  const ids = state.visibleIds.filter(id => chosen.has(id));
  if (ids.length) return choosePlaylist(ids);
}, 'batch-playlist', 'list');
join.title = '加入片单';
join.setAttribute('aria-label', join.title);
const boxes = () => [...document.querySelectorAll('#cards .pick')];
const limit = 200;
let generation = 0;
let loading = false;
new ResizeObserver(([entry]) => {
  bar.style.setProperty('--header-height', entry.target.offsetHeight + 'px');
}).observe($('header'));

function draw(changed = true) {
  if (changed) generation++;
  counter.textContent = '已选 ' + chosen.size + ' / ' + limit + ' 部';
  join.disabled = apply.disabled = loading || !chosen.size;
  for (const box of boxes()) {
    box.parentNode.hidden = bar.hidden;
    box.checked = chosen.has(Number(box.value));
    box.disabled = !box.checked && chosen.size >= limit;
  }
}
function clear() {
  chosen.clear();
  draw();
}
export function selection(id) {
  return {
    count: chosen.size,
    selected: chosen.has(id),
    edit: () => apply.click(),
    clear,
    toggle() {
      if (bar.hidden) $('#batch').click();
      if (!chosen.delete(id)) {
        if (chosen.size >= limit) return notify('最多选择 200 部影片');
        chosen.add(id);
      }
      draw();
    },
  };
}
const selectionTools = el('div', '', 'selection-tools');
selectionTools.append(btn('全选已加载', () => {
  const loaded = state.visibleIds;
  if (loaded.length > limit) return notify('已加载超过 200 部，请分批选择');
  loaded.forEach(id => chosen.add(id));
  draw();
}), btn('取消选择', clear), join);
bar.append(counter, selectionTools, apply);

$('#batch').onclick = () => {
  bar.hidden = !bar.hidden;
  $('#batch').textContent = bar.hidden ? '批量选择' : '退出批量选择';
  $('#batch').setAttribute('aria-label', $('#batch').textContent);
  $('#batch').prepend(icon('check'));
  $('#batch').setAttribute('aria-pressed', !bar.hidden);
  for (const card of document.querySelectorAll('#cards article[data-online]')) card.draggable = bar.hidden;
  clear();
};
document.addEventListener('filter', clear);
document.addEventListener('clear-selection', clear);
document.addEventListener('listed', () => {
  const visible = state.videos;
  for (const vid of chosen) {
    if (!visible.has(vid)) {
      chosen.delete(vid);
      generation++;
    }
  }
  draw(false);
});
document.addEventListener('card', ({ detail: { frame, v } }) => {
  const label = el('label', '', 'pick-box');
  label.hidden = bar.hidden;
  const input = el('input', undefined, 'pick');
  input.type = 'checkbox';
  input.value = v.id;
  input.setAttribute('aria-label', '选择 ' + v.filename);
  input.checked = chosen.has(v.id);
  input.onchange = () => {
    if (input.checked && chosen.size < limit) chosen.add(v.id);
    else chosen.delete(v.id);
    draw();
  };
  label.prepend(input);
  frame.append(label);
});

async function editBatch() {
  const ticket = generation;
  loading = apply.disabled = true;
  let tags;
  try {
    tags = await api('tags?scope=all&sort=count');
  } finally {
    loading = false;
    apply.disabled = !chosen.size;
  }
  if (ticket !== generation) return notify('所选影片已变化，请重新核对');
  const box = dialog('批量整理 · ' + chosen.size + ' 部');
  box.className = 'batch-editor';
  const favorite = options('批量收藏', [['收藏不变', ''], ['设为收藏', 'yes'], ['取消收藏', 'no']]);
  const rating = options('批量评分', [['评分不变', ''], ['清除评分', '0']]);
  stars(rating);
  const [label, names] = field('新增标签（逗号分隔）');
  const fields = el('div', undefined, 'batch-fields');
  for (const control of [favorite, rating]) {
    const wrap = el('label', control.getAttribute('aria-label'));
    wrap.append(control);
    fields.append(wrap);
  }
  const list = el('section', undefined, 'batch-tags');
  const known = new Map(tags.map(t => [tagKey(t.name), t.id]));
  const choices = tags.map(t => {
    const row = el('label', t.name + ' ');
    const action = options(t.name + ' 的操作', [['不变', ''], ['添加', 'add'], ['移除', 'remove']]);
    row.append(action);
    list.append(row);
    return { action, id: t.id };
  });
  const submit = btn('应用更改', async () => {
    if (ticket !== generation) {
      box.close();
      return notify('所选影片已变化，请重新核对');
    }
    const body = {};
    if (favorite.value) body.is_favorite = favorite.value === 'yes';
    if (rating.value) body.rating = Number(rating.value) || null;
    for (const { action, id } of choices) {
      if (action.value) (body[action.value + '_tag_ids'] ??= []).push(id);
    }
    const added = new Set();
    for (const name of names.value.split(/[,，]/).map(s => s.trim()).filter(Boolean)) {
      const key = tagKey(name);
      if (added.has(key)) continue;
      added.add(key);
      const id = known.get(key);
      if (!id) (body.add_tag_names ??= []).push(name);
      else if (body.remove_tag_ids?.includes(id)) {
        names.focus();
        return notify('不能同时添加和移除标签「' + name + '」');
      } else if (!body.add_tag_ids?.includes(id)) (body.add_tag_ids ??= []).push(id);
    }
    if (!Object.keys(body).length) return notify('请先选择要修改的内容');
    submit.disabled = true;
    try {
      const result = await api('videos/batch-meta', 'POST', { ...body, video_ids: [...chosen] });
      box.close();
      clear();
      notify('已更新 ' + result.updated + ' 部，跳过 ' + result.skipped_ids.length + ' 部');
      change();
    } finally {
      submit.disabled = false;
    }
  }, 'btn-primary');
  const actions = el('div', undefined, 'batch-actions');
  actions.append(btn('取消', () => box.close()), submit);
  box.append(fields, label);
  if (tags.length) box.append(el('h3', '已有标签'), list);
  box.append(actions);
}
