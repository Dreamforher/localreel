import { icon } from './icons.js';
import { api, btn, dialog, el, field } from './ui.js';

export function chooseFolder(initialPath, onSelect) {
  const box = dialog('选择主机文件夹');
  box.className = 'folder-picker';
  const toolbar = el('div', undefined, 'folder-tools');
  const location = el('strong', '主机磁盘', 'folder-path');
  const [label, search] = field('筛选文件夹');
  search.type = 'search';
  search.autocomplete = 'off';
  const message = el('p');
  message.setAttribute('role', 'status');
  const list = el('div', undefined, 'folder-list');
  const actions = el('div', undefined, 'folder-tools');
  let current;
  let request = 0;

  const home = btn('主机磁盘', () => load(''));
  const up = btn('上一级', () => load(current.parent));
  const confirm = btn('选择此文件夹', () => {
    box.close();
    onSelect(current);
  });
  confirm.className = 'choose-current';
  toolbar.append(home, up);
  actions.append(btn('取消', () => box.close()), confirm);
  box.append(toolbar, location, label, message, list, actions);

  function render() {
    const query = search.value.trim().toLowerCase();
    const entries = current.folders.filter(item => item.name.toLowerCase().includes(query));
    list.replaceChildren(...entries.map(item => {
      const row = btn(item.name, () => load(item.path));
      row.className = current.path ? 'folder' : 'drive';
      row.prepend(icon(row.className));
      return row;
    }));
    list.scrollTop = 0;
    message.textContent = entries.length ? '' : query ? '没有匹配的文件夹' :
      current.path ? '此文件夹下没有可选的子文件夹' : '没有可用的本地磁盘';
  }

  async function load(path) {
    const ticket = ++request;
    confirm.disabled = up.disabled = search.disabled = true;
    message.textContent = '正在读取…';
    list.replaceChildren();
    try {
      const result = await api('roots/browse', 'POST', { path });
      if (!box.open || ticket !== request) return;
      current = result;
      location.textContent = result.path || '请选择主机上的磁盘';
      search.value = '';
      search.disabled = false;
      up.disabled = result.parent === null;
      confirm.disabled = !result.path;
      render();
    } catch (error) {
      if (ticket !== request || !box.open) return;
      location.textContent = path || '主机磁盘';
      message.textContent = error.message;
      list.append(btn('重试', () => load(path)));
      if (current) list.append(btn('返回原位置', () => load(current.path)));
    }
  }

  search.oninput = render;
  return load(initialPath);
}
