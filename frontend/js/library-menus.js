import { $, api, copyText, downloadMovie, el, emit, notify, state, time } from './ui.js';
import { menuItem, showMenu } from './context-menu.js';
import { selection } from './batch.js';
import { fileActions, folder } from './files.js';
import { confirmVideoDraft, releaseVideo } from './inspector.js';
import { updateMeta } from './organize.js';
import { randomPlay } from './queue.js';
import { addToPlaylist } from './playlists.js';
import { renameRoot, scanRoot, removeRoot } from './settings.js';

export function hostPath(base, relative) {
  if (!relative) return base;
  const separator = base.includes('\\') ? '\\' : '/';
  return base.replace(/[\\/]$/, '') + separator + relative.split('/').join(separator);
}

function ratings(video) {
  const row = el('div');
  row.setAttribute('role', 'group');
  row.setAttribute('aria-label', '快捷评分');
  for (let n = 0; n <= 5; n++) {
    const item = menuItem(n ? 'star' : 'close', n ? String(n) : '', () => updateMeta(video.id, { rating: n || null }));
    item.setAttribute('aria-label', n ? n + ' 星' : '清除评分');
    item.setAttribute('aria-pressed', (video.rating ?? 0) === n);
    row.append(item);
  }
  return row;
}

function videoMenu(event, card, v) {
  const opener = event.target.closest('button') || card.querySelector('.filename');
  const batch = selection(v.id);
  if (batch.selected) {
    return showMenu(event, opener, '批量选择', [[
      menuItem('check', '批量整理（' + batch.count + ' 部）', batch.edit),
      menuItem('minus', '取消勾选此影片', batch.toggle),
      menuItem('close', '清空已选', batch.clear),
    ]], '已选 ' + batch.count + ' 部影片');
  }
  const files = fileActions(v, () => releaseVideo(v.id), () => confirmVideoDraft(v.id));
  const inspect = editTags => emit('inspect', { id: v.id, card, editTags });
  const play = v.last_position_sec > 3
    ? '从 ' + time(v.last_position_sec).padStart(5, '0') + ' 继续播放' : '播放影片';
  const offline = { disabled: !v.is_available };
  const quick = el('div', '', 'menu-quick');
  quick.setAttribute('role', 'group');
  quick.setAttribute('aria-label', '快捷操作');
  const fileShortcut = { ...offline, quick: true };
  quick.append(
    menuItem('play', v.is_available ? play : '播放影片（离线）', () => emit('open', v.id), fileShortcut),
    menuItem('heart', v.is_favorite ? '取消收藏' : '收藏',
      () => updateMeta(v.id, { is_favorite: !v.is_favorite }), { quick: true }),
    menuItem('download', '下载影片', () => downloadMovie(v.id), fileShortcut),
    menuItem('edit', '改名', files.rename, fileShortcut),
  );
  showMenu(event, opener, v.filename, [
    [quick],
    [
      menuItem('panel', '查看 / 编辑资料', () => inspect(false)),
      menuItem('list', '加入播放列表', () => addToPlaylist(v)),
    ],
    [
      ratings(v),
      menuItem('tag', '编辑标签与备注', () => inspect(true)),
      menuItem('check', '加入批量选择', batch.toggle),
    ],
    [
      menuItem('folder', '移动到文件夹…', files.move, offline),
      menuItem('copy', '复制完整路径', () => copyText(hostPath(v.root_path, v.rel_path), '复制完整路径')),
    ],
    [menuItem('trash', '移入回收站', files.trash, { ...offline, danger: true })],
  ]);
}

document.addEventListener('card', ({ detail: { card, v } }) => {
  card.oncontextmenu = event => videoMenu(event, card, v);
});

async function copyFolder(root, node) {
  // The tree uses relative paths (including "" for its root).
  const record = (await api('roots')).find(r => r.id === root.id);
  if (!record) throw Error('该目录已从影片库移除');
  return copyText(hostPath(record.path, node.path), '复制目录路径');
}

export function folderMenu(event, trigger, root, node, actions) {
  const offline = { disabled: !root.is_available };
  const local = root.id === state.root && node.path === state.folder && $('#layer').checked;
  const browse = [
    menuItem('folder', '打开此文件夹', actions.open),
    menuItem('shuffle', '在此文件夹随机播放', () => {
      actions.closeDrawer();
      return randomPlay(new URLSearchParams({ root_id: root.id, folder: node.path, include_subfolders: true }));
    }, offline),
    menuItem('list', local ? '包含子目录' : '仅看当前层', () => actions.open(!local)),
  ];
  if (actions.toggleChildren) {
    browse.push(menuItem(actions.expanded ? 'up' : 'down', actions.expanded ? '收起子目录' : '展开子目录', actions.toggleChildren));
  }
  const groups = [browse, [
    menuItem('plus', '在此新建子文件夹', async () => {
      const created = await folder(root.id, node.path);
      if (created) notify('已新建 ' + created);
    }, offline),
    menuItem('copy', '复制目录路径', () => copyFolder(root, node)),
  ]];
  if (node === root) {
    groups.push([
      menuItem('refresh', '扫描此目录', () => scanRoot(root)),
      menuItem('edit', '修改显示别名', () => renameRoot(root)),
    ], [menuItem('trash', '从影片库移除此目录', () => removeRoot(root), { danger: true })]);
  }
  showMenu(event, trigger, node.name, groups);
}
