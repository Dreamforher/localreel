import { $, api, btn, bytes, change, dialog, el, notify, promptDialog, safe, settingRow } from './ui.js';

function download(label, path) {
  const link = el('a', label);
  link.href = '/api/backup/' + path;
  link.download = '';
  return link;
}

export function backupPanel(box) {
  const list = el('div', '', 'backup-list');
  async function load() {
    const records = await api('backup/list');
    list.replaceChildren();
    if (!records.length) list.append(el('small', '尚无备份'));
    for (const item of records) {
      const restore = btn('恢复', () => promptDialog({
        title: '恢复数据库',
        label: '将用 ' + item.name + ' 覆盖片库，系统会先备份当前库。请输入“恢复”',
        action: '确认恢复',
        async submit(value) {
          if (value !== '恢复') throw Error('请输入恢复');
          await api('backup/restore', 'POST', { name: item.name });
          location.reload();
        }
      }));
      const row = settingRow(item.name, new Date(item.created_at).toLocaleString() + ' · ' + bytes(item.size_bytes),
        download('下载', 'download/' + item.name), restore);
      row.title = 'SHA-256 ' + item.sha256;
      list.append(row);
    }
  }
  const file = el('input');
  file.type = 'file';
  file.accept = '.json';
  file.onchange = safe(async () => {
    if (!file.files.length) return;
    const data = JSON.parse(await file.files[0].text());
    const preview = await api('backup/import-json', 'POST', { data, dry_run: true });
    const modal = dialog('导入预览');
    modal.append(el('p', '匹配 ' + preview.matched + ' 部，跳过 ' + preview.skipped +
      ' 部，导入片单 ' + preview.playlists_imported + ' 个。将合并标签、收藏和备注，采用导入的评分。'),
    btn('确认导入', async () => {
      const result = await api('backup/import-json', 'POST', { data });
      modal.close();
      notify('已更新 ' + result.updated + ' 部影片');
      change();
    }, 'btn-primary'));
  });
  box.append(settingRow('数据库快照', '仅包含数据库，影片文件请另行备份。', btn('立即备份', async () => {
    await api('backup/create', 'POST');
    await load();
    notify('备份已保存');
  }), btn('备份列表', load)), list,
  settingRow('便携元数据 JSON', '按目录和相对路径匹配，找不到时使用文件名与大小。',
    download('导出 JSON', 'export-json'), btn('导入 JSON', () => { file.value = ''; file.click(); })));
}

function transfer(file, destination, container) {
  const progress = el('progress');
  progress.max = file.size;
  progress.value = 0;
  const status = el('small', '等待上传');
  let id, controller, cancelled = false;
  const retry = btn('重试', run);
  const cancel = btn('取消', async () => {
    cancelled = true;
    controller?.abort();
    if (id) await api('uploads/' + id, 'DELETE');
    row.remove();
  });
  const row = settingRow(file.name, status, retry, cancel);
  row.firstChild.append(progress);
  container.append(row);
  async function run() {
    retry.hidden = true;
    status.textContent = '准备上传';
    controller = new AbortController();
    try {
      if (!id) {
        const result = await api('uploads', 'POST', { ...destination, filename: file.name, size_bytes: file.size });
        id = result.id;
        if (cancelled) return await api('uploads/' + id, 'DELETE');
      }
      const path = 'uploads/' + id;
      const head = await fetch('/api/' + path, { method: 'HEAD', signal: controller.signal });
      if (!head.ok) throw Error('无法读取上传进度');
      let offset = Number(head.headers.get('Upload-Offset'));
      let target = file.name;
      while (offset < file.size) {
        const response = await api(path, 'PATCH', undefined, {
          headers: { 'Upload-Offset': String(offset) },
          body: file.slice(offset, offset + 4 * 1024 * 1024),
          signal: controller.signal
        });
        progress.value = offset = response.offset;
        status.textContent = bytes(offset) + ' / ' + bytes(file.size);
        target = response.rel_path;
      }
      progress.value = file.size;
      status.textContent = '已上传 · ' + target;
      cancel.remove();
      change();
    } catch (error) {
      if (cancelled) return;
      status.textContent = error.message;
      retry.hidden = false;
    }
  }
  return () => cancelled ? undefined : run();
}

let uploads;
$('#upload').onclick = safe(async () => {
  $('#secondary').hidePopover();
  const roots = (await api('folders/tree')).filter(r => r.is_available);
  if (!roots.length) return notify('请先添加在线片库目录');
  const box = dialog('上传影片');
  box.className = 'upload-dialog';
  const root = el('select');
  const folder = el('select');
  const files = el('input');
  files.type = 'file';
  files.multiple = true;
  files.accept = '.mp4,.webm,.mov,.m4v,.mkv';
  for (const r of roots) root.add(new Option(r.name, r.id));
  root.onchange = () => {
    folder.replaceChildren();
    function add(node) {
      folder.add(new Option(node.path || '根目录', node.path));
      node.children.forEach(add);
    }
    add(roots[root.selectedIndex]);
  };
  root.onchange();
  for (const [name, field] of [['目标片库', root], ['目标目录', folder], ['选择影片', files]]) {
    const label = el('label', name);
    label.append(field);
    box.append(label);
  }
  uploads ??= el('div');
  box.append(el('small', '同名文件自动编号。关闭窗口后上传会继续。'), btn('开始上传', async () => {
    if (!files.files.length) return notify('请选择影片');
    const destination = { root_id: Number(root.value), folder: folder.value };
    const jobs = Array.from(files.files, f => transfer(f, destination, uploads));
    files.value = '';
    for (const run of jobs) await run();
  }, 'btn-primary'), uploads);
});
