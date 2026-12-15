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
        btn('层级与别名', () => relations(tag, tags)),
        btn('改名或合并', () => edit(tag, tags)),
        btn('删除', () => remove(tag), 'btn-danger'));
      rows.append(row);
    }
  }

  function relations(tag, tags) {
    const editor = dialog('层级与别名 · ' + tag.name);
    editor.className = 'tag-relations';
    const path = 'tags/' + tag.id;
    const parent = options('父标签', [['无父标签', ''],
      ...tags.filter(t => t.id !== tag.id).map(t => [t.name, t.id])]);
    parent.value = tag.parent_id || '';
    const [label, alias] = field('新别名');
    alias.placeholder = '输入后可按别名检索';
    const aliases = el('div', '', 'tag-aliases');
    const drawAliases = () => aliases.replaceChildren(...tag.aliases.map(item =>
      btn('移除别名 · ' + item.alias, async () => {
        await api(path + '/aliases/' + item.id, 'DELETE');
        tag.aliases = tag.aliases.filter(a => a.id !== item.id);
        drawAliases();
        change();
      })));
    drawAliases();
    editor.append(el('strong', '父标签'), parent, btn('保存父标签', async () => {
      const result = await api(path + '/hierarchy', 'PATCH', { parent_id: Number(parent.value) || null });
      tag.parent_id = result.parent_id;
      change();
      notify('已保存父标签');
    }), aliases, label, btn('添加别名', async () => {
      tag.aliases.push(await api(path + '/aliases', 'POST', { alias: alias.value }));
      alias.value = '';
      drawAliases();
      change();
    }));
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
const rename = btn('批量改名', renameBatch);
rename.dataset.short = '改名';
rename.setAttribute('aria-label', '批量改名');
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
  rename.disabled = join.disabled = apply.disabled = loading || !chosen.size;
  for (const box of boxes()) {
    box.parentNode.hidden = bar.hidden;
    box.checked = chosen.has(Number(box.value));
    box.disabled = !box.checked && chosen.size >= limit;
  }
}
let anchor;
function clear() {
  anchor = undefined;
  chosen.clear();
  draw();
}

function enter() {
  if (bar.hidden) $('#batch').click();
}

function choose(ids, replace = false, warn = true) {
  if (replace) chosen.clear();
  for (const id of ids) {
    if (chosen.has(id)) continue;
    if (chosen.size === limit) {
      if (warn) notify('最多选择 200 部影片');
      break;
    }
    chosen.add(id);
  }
  draw();
}

export function selectLoaded() {
  enter();
  choose(state.visibleIds);
}

function pick(id, range) {
  enter();
  const ids = state.visibleIds;
  const start = ids.indexOf(anchor);
  const end = ids.indexOf(id);
  if (range && start >= 0 && end >= 0) {
    return choose(ids.slice(Math.min(start, end), Math.max(start, end) + 1));
  }
  anchor = id;
  if (chosen.delete(id)) draw();
  else choose([id]);
}

export function selection(id) {
  return {
    count: chosen.size,
    selected: chosen.has(id),
    edit: () => apply.click(),
    clear,
    toggle: () => pick(id),
  };
}
const selectionTools = el('div', '', 'selection-tools');
const all = btn('全选已加载', selectLoaded);
const reset = btn('取消选择', clear);
for (const [button, short] of [[all, '全选'], [reset, '取消'], [apply, '整理']]) {
  button.setAttribute('aria-label', button.textContent);
  button.dataset.short = short;
}
selectionTools.append(all, btn('反选', () => choose(state.visibleIds.filter(id => !chosen.has(id)), true)),
  reset, join, rename);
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
  input.onclick = event => pick(v.id, event.shiftKey);
  label.prepend(input);
  frame.append(label);
});

const grid = $('#cards');
// Capture before cover playback and the delayed inspector click.
grid.addEventListener('click', event => {
  if (bar.hidden && !event.ctrlKey && !event.metaKey) return;
  const card = event.target.closest('article[data-id]');
  if (!card || event.target.closest('button:not(.cover,.filename),label,input,a')) return;
  event.stopPropagation();
  pick(Number(card.dataset.id), event.shiftKey);
}, true);

grid.addEventListener('pointerdown', event => {
  if (event.target !== grid || event.pointerType !== 'mouse' || event.button !== 0) return;
  event.preventDefault();
  const { clientX: x, clientY: y, pointerId } = event;
  const base = event.ctrlKey || event.metaKey ? [...chosen] : [];
  const rect = el('div', '', 'marquee');
  let warned = false;
  grid.setPointerCapture(pointerId);
  function move(e) {
    if (e.pointerId !== pointerId) return;
    const width = Math.abs(e.clientX - x), height = Math.abs(e.clientY - y);
    if (!rect.isConnected) {
      if (Math.max(width, height) < 5) return;
      // Defer the toolbar's layout shift until the mouse is released.
      if (bar.hidden) bar.classList.add('marquee-start');
      enter();
      $('#batch').addEventListener('click', finish);
      document.body.append(rect);
    }
    const left = Math.min(x, e.clientX), top = Math.min(y, e.clientY);
    Object.assign(rect.style, {
      left: left + 'px', top: top + 'px', width: width + 'px', height: height + 'px',
    });
    const ids = new Set(base);
    for (const card of grid.querySelectorAll('article')) {
      const b = card.getBoundingClientRect();
      if (b.right >= left && b.left <= left + width && b.bottom >= top && b.top <= top + height) {
        ids.add(Number(card.dataset.id));
      }
    }
    if (ids.size === chosen.size && [...ids].every(id => chosen.has(id))) return;
    choose(ids, true, !warned);
    warned ||= ids.size > limit;
  }
  grid.addEventListener('pointermove', move);
  function finish() {
    grid.removeEventListener('pointermove', move);
    grid.removeEventListener('lostpointercapture', finish);
    $('#batch').removeEventListener('click', finish);
    bar.classList.remove('marquee-start');
    rect.remove();
  }
  grid.addEventListener('lostpointercapture', finish);
});

function renameBatch() {
  const ids = [...chosen];
  const path = 'videos/batch-rename/';
  let busy = false;
  const box = dialog('批量改名', () => { if (!busy) box.close(); });
  box.className = 'rename-dialog';
  const mode = options('改名模式', [['模板模式', 'template'], ['正则替换', 'regex']]);
  const fields = [
    ['template', '命名模板', '{name}_{index:02d}'], ['start_index', '起始序号', '1'],
    ['prefix', '前缀'], ['suffix', '后缀'], ['pattern', '正则表达式'], ['replacement', '替换为'],
  ];
  const controls = fields.map(([key, title, value]) => {
    const [label, input] = field(title, value);
    if (key === 'start_index') {
      input.type = 'number';
      input.min = 0;
    }
    return { key, label, input };
  });
  const help = el('small', '可用 {folder}、{name}、{index:02d}、{prefix}、{suffix}，扩展名保持不变。');
  const preview = el('section');
  preview.setAttribute('aria-live', 'polite');
  let version = 0, timer, payload;
  const submit = btn('确认改名', async () => {
    if (!payload || busy) return;
    busy = submit.disabled = true;
    controls.forEach(c => { c.input.disabled = true; });
    mode.disabled = true;
    try {
      const result = await api(path + 'apply', 'POST', payload);
      clear();
      change();
      const undo = btn('撤销批量改名', async () => {
        undo.disabled = true;
        try {
          await api(path + 'undo/' + result.batch_id, 'POST');
          change();
          box.close();
          notify('已撤销批量改名');
        } finally {
          undo.disabled = false;
        }
      });
      box.replaceChildren(box.firstChild, el('p', '已改名 ' + result.renamed_count + ' 部影片'), undo);
    } catch (error) {
      controls.forEach(c => { c.input.disabled = false; });
      mode.disabled = false;
      update();
      throw error;
    } finally {
      busy = false;
    }
  }, 'btn-primary');
  function update() {
    const ticket = ++version;
    clearTimeout(timer);
    payload = null;
    submit.disabled = true;
    preview.textContent = '正在预览…';
    const rule = { video_ids: ids, mode: mode.value };
    help.hidden = mode.value === 'regex';
    controls.forEach(({ key, label, input }) => {
      label.hidden = ['pattern', 'replacement'].includes(key) !== help.hidden;
      if (!label.hidden) rule[key] = key === 'start_index' ? Number(input.value) : input.value;
    });
    timer = setTimeout(async () => {
      try {
        const result = await api(path + 'preview', 'POST', rule);
        if (ticket !== version || !box.open) return;
        preview.replaceChildren(...result.items.map(item => el('p',
          item.old_name + ' → ' + item.new_name + (item.conflict ? ' · 冲突：' + item.conflict : ''),
          item.conflict ? 'rename-conflict' : '')));
        payload = { ...rule, digest: result.digest };
        submit.disabled = result.items.some(i => i.conflict) || !result.items.some(i => i.changed);
      } catch (error) {
        if (ticket === version) preview.textContent = error.message;
      }
    }, 180);
  }
  box.append(mode, help, ...controls.map(c => c.label), preview, submit);
  box.oninput = mode.onchange = update;
  box.addEventListener('close', () => clearTimeout(timer));
  update();
}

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
