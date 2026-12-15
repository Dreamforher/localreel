import { icon } from './icons.js';
import { $, api, btn, bytes, change, dialog, downloadMovie, el, emit, notify, promptDialog, safe, state } from './ui.js';

const phases = {
  new: '准备复制',
  copy: '复制与校验',
  verified: '发布目标',
  indexed: '清理原副本',
};

function drawJobs(node, status) {
  node.replaceChildren();
  for (const m of status.moves) {
    const row = el('div', undefined, 'row');
    row.append(el('p', m.src_rel + ' → ' + m.dst_rel + ' · ' + ([phases[m.phase], m.error].filter(Boolean).join(' · '))));
    if (m.token && m.phase !== 'indexed') {
      row.append(
        btn('取消移动', async () => {
          if (!confirm('取消该跨盘移动任务？源文件将保留在原位置。')) return;
          await api('moves/' + m.token, 'DELETE');
          notify('已取消移动任务');
          change();
        })
      );
    }
    node.append(row);
  }
}



document.addEventListener('status', ({ detail: s }) =>
  document.querySelectorAll('.moves').forEach(n => drawJobs(n, s))
);

export async function folder(rid, path) {
  if (!rid) throw Error('请先选择根目录或文件夹');
  const result = await promptDialog({
    title: '新建文件夹', label: '新文件夹名称', action: '创建',
    submit: name => api('folders', 'POST', { root_id: rid, folder: path, name }),
  });
  if (!result) return;
  emit('folder-created', { rid, path: result.folder });
  change();
  return result.folder;
}

$('#mkdir').onclick = safe(() => folder(state.root, state.folder));

export async function moveVideo(id, dest) {
  const result = await api('videos/' + id + '/move', 'POST', dest);
  change();
  notify(result.message || '已移动至 ' + result.rel_path);
}

async function picker(v, release) {
  let busy = false;
  const cancel = () => { if (!busy) box.close(); };
  const box = dialog('移动影片', cancel);
  box.className = 'move-picker';
  const summary = el('p', v.filename, 'move-summary');
  const search = el('input');
  search.type = 'search';
  search.placeholder = '搜索目标目录';
  search.setAttribute('aria-label', search.placeholder);
  const list = el('div', undefined, 'move-list');
  list.setAttribute('role', 'group');
  list.setAttribute('aria-label', '目标文件夹');
  const status = el('p', '正在读取目录…');
  status.setAttribute('role', 'status');
  const actions = el('div', undefined, 'dialog-actions');
  const create = btn('新建目标文件夹', async () => {
    const { root_id, folder: parent } = selected.dest;
    const path = await folder(root_id, parent);
    if (path && box.open) {
      search.value = '';
      await draw(root_id, path);
    }
  }, 'create-folder', 'plus');
  const move = btn('移动到这里', async () => {
    const dest = selected.dest;
    busy = box.inert = true;
    updateActions();
    try {
      if (!await release()) return;
      await moveVideo(v.id, dest);
      box.close();
    } finally {
      busy = box.inert = false;
      updateActions();
    }
  }, 'btn-primary');
  actions.append(create, btn('取消', cancel), move);
  box.append(summary, search, list, actions);
  search.focus();
  let selected;
  let options = [];

  function updateActions() {
    const unavailable = busy || !selected || selected.row.hidden;
    create.disabled = unavailable;
    move.disabled = unavailable || selected.current;
  }

  function choose(option) {
    selected?.row.setAttribute('aria-pressed', 'false');
    selected = option;
    selected.row.setAttribute('aria-pressed', 'true');
    updateActions();
  }

  function filter() {
    const query = search.value.trim().toLowerCase();
    for (const { row, path } of options) row.hidden = !path.includes(query);
    status.hidden = options.some(o => !o.row.hidden);
    status.textContent = options.length ? '没有匹配的目录' : '无可用目录';
    list.classList.toggle('searching', !!query);
    updateActions();
  }
  search.oninput = () => {
    filter();
    list.scrollTop = 0;
  };

  async function draw(rid, path) {
    selected = null;
    search.readOnly = true;
    updateActions();
    list.replaceChildren(status);
    status.hidden = false;
    status.textContent = '正在读取目录…';
    options = [];
    function add(root, node, depth) {
      const fullPath = node.path ? root.name + '/' + node.path : root.name;
      const current = root.id === v.root_id && node.path === v.folder_rel_path;
      const row = btn('', () => choose(option), 'move-target', depth ? 'folder' : 'drive');
      const option = { row, current, path: fullPath.toLowerCase(), dest: { root_id: root.id, folder: node.path } };
      row.style.setProperty('--depth', depth);
      row.title = fullPath;
      row.setAttribute('aria-pressed', 'false');
      row.append(el('span', node.name, 'target-name'), el('span', fullPath, 'target-path'));
      if (current) row.append(el('small', '当前位置', 'current-badge'));
      row.append(icon('check'));
      list.append(row);
      options.push(option);
      if (rid === root.id && path === node.path) choose(option);
      node.children.forEach(c => add(root, c, depth + 1));
    }
    let roots;
    try {
      roots = await api('folders/tree');
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    if (!box.open) return;
    search.readOnly = false;
    for (const root of roots) {
      if (root.is_available) add(root, root, 0);
    }
    filter();
    selected?.row.scrollIntoView({ block: 'nearest' });
  }

  await draw(v.root_id, v.folder_rel_path);
}

export function fileActions(v, release, confirmDraft) {
  // A failed validation can be retried after the player has already saved and closed.
  let released = false;
  async function releaseOnce() {
    if (!released) released = await release();
    return released;
  }
  return {
    async rename() {
      if (!confirmDraft()) return;
      const result = await promptDialog({
        title: '重命名影片', label: '片名', action: '重命名',
        value: v.filename.slice(0, -v.ext.length), suffix: v.filename.slice(-v.ext.length),
        submit: async name => {
          if (await releaseOnce()) return api('videos/' + v.id + '/rename', 'POST', { name });
        },
      });
      if (!result) return;
      change();
      notify('已改名');
    },
    move: () => confirmDraft() && picker(v, releaseOnce),
    async trash() {
      if (!confirmDraft()) return;
      if (!confirm('将「' + v.filename + '」移入回收站？')) return;
      if (!await release()) return;
      await api('videos/' + v.id, 'DELETE');
      change();
      notify('已移入回收站');
    },
  };
}

document.addEventListener('details', ({ detail: { d, v, release, confirmDraft } }) => {
  const actions = fileActions(v, release, confirmDraft);
  const group = el('div', '', 'detail-card file-actions');
  d.append(group);
  group.append(
    btn('下载影片', () => downloadMovie(v.id), '', 'download'),
    btn('改名', actions.rename, '', 'edit'),
    btn('移动', actions.move, '', 'folder'),
    btn('移入回收站', actions.trash, 'btn-danger', 'trash')
  );
});

export function showTrashSummary(list, totals, { exactSize = false } = {}) {
  const count = totals.reduce((sum, root) => sum + root.count, 0);
  const size = totals.reduce((sum, root) => sum + root.bytes, 0);
  const heading = el('h3', '分根目录账面容量 · .trash');
  const roots = el('div', '', 'trash-roots');
  list.classList.add('trash-summary');
  list.replaceChildren(heading, el('strong', '共 ' + count + ' 项 · ' + bytes(size)), roots);
  for (const root of totals) {
    const chip = el('span');
    const path = el('code', root.root_path);
    path.title = root.root_path;
    chip.append(path, el('span', root.count + ' 项 · ' + bytes(root.bytes) + (root.is_configured ? '' : ' · 已移除')));
    chip.title = root.bytes + ' 字节';
    if (exactSize) chip.append('（' + chip.title + '）');
    roots.append(chip);
  }
  const note = el('small', '按数据库记录汇总，含手动清理后的留档条目。实际释放空间取决于文件是否仍在及硬链接情况。清理缺失记录不会永久删除磁盘文件。清空回收站将永久删除文件，相关查重批次将无法撤销。');
  note.prepend(icon('info'));
  list.append(note);
}

export async function openTrash() {
  const box = dialog('回收站');
  box.className = 'trash-dialog';
  const summary = el('section');
  const list = el('section', '', 'trash-list');
  async function preview(scope, video_id) {
    const params = video_id ? { scope, video_id } : { scope };
    const result = await api('trash/purge-preview?' + new URLSearchParams(params));
    const missing = scope === 'missing';
    const action = missing ? '清理缺失记录' : '永久删除';
    const message = '缺失 ' + result.missing_count + ' 项，删除 ' + result.file_count +
      ' 个文件，预计释放 ' + bytes(result.reclaim_bytes) + '，跳过 ' + result.skipped_count +
      ' 项。将使 ' + result.affected_undo_batches + ' 个查重批次失效。';
    async function execute(confirm_text) {
      const response = await api('trash/' + (missing ? 'purge-missing' : 'purge'), 'POST',
        { ...params, token: result.token, confirm_text });
      notify('已清理 ' + response.missing_count + ' 条记录，删除 ' + response.deleted_count +
        ' 个文件，释放 ' + bytes(response.reclaimed_bytes) + '，跳过 ' + response.skipped_count + ' 项');
      change();
      await draw();
    }
    if (missing) {
      const modal = dialog(action);
      modal.append(el('p', message), btn('确认清理', async () => {
        await execute('');
        modal.close();
      }));
    } else {
      await promptDialog({ title: action, label: message + '操作不可撤销，请输入“永久删除”',
        action: '确认删除', submit: execute });
    }
  }
  const actions = el('div', '', 'purge-actions');
  actions.append(btn('清理缺失记录', () => preview('missing')),
    btn('清空回收站', () => preview('all'), 'btn-danger'));
  box.append(actions, summary, list);

  async function draw() {
    const [rows, totals] = await Promise.all([api('trash'), api('trash/summary')]);
    showTrashSummary(summary, totals);
    list.replaceChildren();
    if (!rows.length) {
      const empty = el('div', '回收站为空', 'trash-empty');
      empty.prepend(icon('trash'));
      list.append(empty);
    }
    for (const r of rows) {
      const row = el('div', undefined, 'trash-item');
      const emblem = el('span', '', 'trash-icon');
      emblem.append(icon('film'));
      const details = el('div');
      details.append(
        el('strong', r.filename),
        el('code', r.root_name + ' / ' + r.rel_path + (r.is_configured ? '' : ' · 根目录已移除')),
        el('small', bytes(r.size_bytes) + ' · 移入于 ' + new Date(r.deleted_at).toLocaleString())
      );
      const restore = btn('一键还原', async () => {
        restore.disabled = true;
        try {
          const result = await api('trash/' + r.id + '/restore', 'POST');
          notify('已还原至 ' + result.rel_path);
          change();
          await draw();
        } finally {
          restore.disabled = false;
        }
      }, 'restore', 'restore');
      const buttons = el('div', '', 'purge-actions');
      buttons.append(restore, btn('永久删除', () => preview('single', r.id), 'btn-danger'));
      row.append(emblem, details, buttons);
      list.append(row);
    }
  }

  await draw();
}

$('#trash').onclick = safe(openTrash);
