import { playbackSettings } from './playback-settings.js';
import { spriteSettings } from './sprites.js';
import { openDuplicates } from './duplicates.js';
import { icon } from './icons.js';
import { $, api, btn, change, dialog, el, emit, field, notify, promptDialog, safe, settingRow } from './ui.js';
import { chooseFolder } from './folder-picker.js';
import { isDesktop, pickFolder, getAutostart, setAutostart, onAutostartChanged } from './desktop.js';
import { preferences } from './preferences.js';
import { network, passwordPanel } from './network.js';
import { openTrash, showTrashSummary } from './files.js';
import { closeInspector } from './inspector.js';

const center = $('#center');
const library = $('#library');
const scenes = $('#scenes');
const panes = $('#panes');
const health = $('#health');
let scroll;
let records = [];
let status;
let offline = false;

function scene(id, name, scope = '主机') {
  const panel = el('section');
  panel.id = id;
  const heading = el('h2', name);
  const tab = btn(name, () => {
    for (const item of scenes.children) item.removeAttribute('aria-current');
    tab.setAttribute('aria-current', 'true');
    for (const item of panes.children) item.hidden = item !== panel;
    if (panel === security) {
      safe(network)(addresses, true);
      safe(passwordPanel)(password);
    }
    if (panel === maintenance) {
      safe(storage)();
      loadSprites();
    }
    window.scrollTo(0, 0);
  });
  tab.setAttribute('aria-controls', id);
  const badge = el('span', scope, 'scope');
  if (scope === '本机') badge.classList.add('local');
  tab.prepend(icon({ roots: 'folder', appearance: 'sun', playback: 'play', security: 'shield', maintenance: 'drive' }[id]));
  tab.append(badge);
  heading.append(badge.cloneNode(true));
  scenes.append(tab);
  panel.append(heading);
  panes.append(panel);
  return panel;
}

function card(parent, name) {
  const box = el('div', '', 'setting-card');
  if (name) box.append(el('h3', name));
  parent.append(box);
  return box;
}

const directories = scene('roots', '片库目录');
const appearance = scene('appearance', '外观与偏好', '本机');
const playback = scene('playback', '播放与控制', '本机');
playbackSettings(card(playback, '当前浏览器的播放偏好'));
const security = scene('security', '局域网与安全');
const maintenance = scene('maintenance', '任务与存储维护');
preferences(card(appearance, '当前浏览器的显示设置'));
if (isDesktop) {
  const toggle = el('input', undefined, 'switch');
  toggle.type = 'checkbox';
  toggle.setAttribute('aria-label', '开机自启动');
  const label = el('label');
  label.append(toggle);
  card(appearance, '桌面应用').append(settingRow('开机自启动', '登录 Windows 后自动启动映库', label));
  const update = enabled => { toggle.checked = enabled; };
  onAutostartChanged(update);
  async function sync(write) {
    toggle.disabled = true;
    try {
      update(await (write ? setAutostart(toggle.checked) : getAutostart()));
    } catch (error) {
      if (write) update(!toggle.checked);
      notify('无法同步开机自启动设置：' + error);
    } finally {
      toggle.disabled = false;
    }
  }
  toggle.onchange = () => sync(true);
  sync(false);
}
const addresses = el('div', '', 'addresses');
card(security, '局域网直连').append(addresses);
const password = card(security);
const scans = card(maintenance);
const progress = el('p');
const errors = el('small');
scans.append(settingRow('后台扫描与跨盘移动', progress, btn('重新扫描', () => $('#scan').click(), '', 'refresh')),
  errors, el('div', '', 'moves'));
const media = card(maintenance);
const summary = el('p');
const issue = el('small');
const retry = btn('重试全部失败项', retryFailures);
const quickRetry = btn('重试全部失败项', retryFailures, 'btn-primary', 'refresh');
quickRetry.hidden = true;
health.append(quickRetry);

async function retryFailures() {
  quickRetry.disabled = retry.disabled = true;
  try {
    const result = await api('scan/retry-failed', 'POST');
    notify('已安排 ' + result.scheduled + ' 项');
    emit('poll');
  } finally {
    quickRetry.disabled = retry.disabled = false;
  }
}

const clean = btn('清理无主封面缓存', async () => {
  clean.disabled = true;
  try {
    const result = await api('maintenance/clean-thumbnails', 'POST');
    notify('已清理 ' + result.removed + ' 张无主封面');
  } finally {
    clean.disabled = false;
  }
});
media.append(settingRow('媒体封面与缓存维护', summary, retry), issue,
  settingRow('无主封面缓存', '仅清理数据库无对应 ID 的纯数字 .jpg。离线、已移除、缺失和回收站影片的封面均会保留。', clean));
card(maintenance).append(settingRow('重复影片检测', '核对相同文件或画面相似的影片，合并资料并移入回收站。',
  btn('重复影片', openDuplicates, '', 'copies')));
const capacity = card(maintenance);
const loadSprites = spriteSettings(card(maintenance));
let storageRequest = 0;
async function storage() {
  const ticket = ++storageRequest;
  const totals = await api('trash/summary');
  if (ticket !== storageRequest) return;
  const totalsList = el('div');
  showTrashSummary(totalsList, totals, { exactSize: true });
  const title = totalsList.firstElementChild;
  title.remove();
  capacity.replaceChildren(settingRow(title.textContent, totalsList, btn('打开回收站', openTrash, '', 'trash')));
}

function update() {
  const s = status;
  const online = records.filter(r => r.is_available).length;
  const failed = offline || s?.failed || s?.errors.length || s?.moves.some(m => m.error);
  const state = failed ? 'failed' : s?.scanning.length ? 'busy' : '';
  for (const lamp of document.querySelectorAll('#actions .dot,#health .dot')) lamp.className = 'dot ' + state;
  const label = health.querySelector('.status-pill span');
  const metrics = health.querySelector('.metrics');
  if (offline || !s) {
    label.textContent = offline ? '连接失败' : '连接中';
    quickRetry.hidden = true;
    metrics.textContent = $('#jobs').textContent =
      offline ? '连接状态同步失败，将自动重试…' : '正在连接主机…';
    return;
  }
  const scan = s.scanning.length ? '正在扫描 ' + s.scanning_names.join('、') : '扫描空闲';
  const jobs = '跨盘移动 ' + s.moves.length + ' · 媒体待处理 ' + s.pending + ' · 失败 ' + s.failed;
  label.textContent = failed ? '有失败项' : s.scanning.length ? '扫描中' : '主机在线';
  metrics.textContent = records.length + ' 个目录（在线 ' + online +
    ' / 离线 ' + (records.length - online) + '） · ' + scan + ' · ' + jobs;
  quickRetry.hidden = !s.failed;
  $('#jobs').textContent = [scan, jobs, ...s.errors].join(' · ');
  progress.textContent = scan + ' · 跨盘移动 ' + s.moves.length;
  errors.textContent = s.errors.join(' · ');
  summary.textContent = '媒体待处理 ' + s.pending + ' · 媒体失败 ' + s.failed;
  issue.textContent = s.media_error ? '媒体提取错误 · ' + s.media_error : '';
}
document.addEventListener('status', e => {
  status = e.detail;
  offline = false;
  update();
});
document.addEventListener('sync-failed', () => {
  offline = true;
  update();
});

export async function renameRoot(root) {
  const result = await promptDialog({
    title: '修改根目录别名', label: '显示别名', value: root.name, action: '保存',
    submit: name => api('roots/' + root.id, 'PATCH', { name }),
  });
  if (result) change();
}

export async function scanRoot(root) {
  await api('scan', 'POST', { root_id: root.id });
  emit('poll');
}

export async function removeRoot(root) {
  if (!confirm('从影片库移除「' + root.name + '」？磁盘文件与回收站还原记录将保留。')) return;
  await api('roots/' + root.id, 'DELETE');
  change();
}

function addRoot() {
  const box = dialog('添加影片目录');
  box.className = 'add-root';
  const form = el('form');
  const [pathLabel, path] = field('主机目录绝对路径');
  path.required = true;
  const [aliasLabel, alias] = field('别名（可选）');
  const location = el('div', undefined, 'root-location');
  let selectedIdentity;
  path.oninput = () => { selectedIdentity = undefined; };
  location.append(pathLabel, btn('选择文件夹', () => {
    chooseFolder(path.value, folder => {
      path.value = folder.path;
      selectedIdentity = folder.storage_identity;
      alias.focus();
    });
  }, '', 'folder'));
  const actions = el('div', '', 'folder-tools');
  const add = el('button', '添加根目录', 'btn-primary');
  add.type = 'submit';
  actions.append(btn('取消', () => box.close()), add);
  form.append(location, aliasLabel, actions);
  box.append(form);
  path.focus();
  form.onsubmit = safe(async event => {
    event.preventDefault();
    if (add.disabled) return;
    add.disabled = true;
    try {
      await api('roots', 'POST', { path: path.value, name: alias.value, storage_identity: selectedIdentity });
      box.close();
      await reload();
      change();
      notify('已安排扫描');
    } finally {
      add.disabled = false;
    }
  });
  if (isDesktop) {
    pickFolder().then(selected => {
      if (!selected || !box.open || path.value || add.disabled) return;
      path.value = selected;
      form.requestSubmit();
    }).catch(error => {
      if (box.open) notify('目录选择失败，请手动输入路径：' + error);
    });
  }
}

function scanSummary(scan) {
  const footer = el('div', '', 'scan-summary');
  if (!scan) {
    footer.append(el('small', '上次成功 · 尚无'));
    return footer;
  }
  const details = el('details');
  const strip = el('summary');
  const failed = scan.status === 'failed';
  const status = el('span', failed ? '扫描失败，沿用旧索引' : '扫描成功', failed ? 'failed' : '');
  const when = scan.last_success ? new Date(scan.last_success).toLocaleString() : '尚无';
  const history = el('span', '', 'scan-history');
  history.append(status, el('span', '上次成功 ' + when));
  const metrics = el('span', '', 'scan-metrics');
  for (const [label, count] of [['新增', scan.added], ['更新', scan.updated],
    ['新缺失', scan.missing], ['跳过', scan.skipped]]) {
    metrics.append(el('span', label + ' ' + count));
  }
  const more = el('span', '', 'scan-more');
  if (scan.samples.length) more.append(el('span', '跳过或错误'));
  more.append(scan.samples.length ? '样例' : '明细', icon('down'));
  strip.append(history, metrics, more);
  const body = el('div', '', 'scan-details');
  body.append(el('p', '更新明细 · 唯一移动 ' + scan.moved + '、重新出现 ' + scan.reappeared));
  if (scan.samples.length) {
    body.append(el('strong', '跳过或错误样例'), ...scan.samples.slice(0, 20).map(text => el('p', text)));
  }
  details.append(strip, body);
  footer.append(details);
  return footer;
}

function setupRoots() {
  const roots = el('section');
  const toggle = btn('添加影片目录', addRoot, 'btn-primary', 'plus');
  toggle.setAttribute('aria-haspopup', 'dialog');
  directories.querySelector('h2').append(toggle);
  let version = 0;

  async function refreshRoots() {
    const ticket = ++version;
    const result = await api('roots');
    if (center.hidden || ticket !== version) return;
    records = result;
    update();
    toggle.replaceChildren(icon('plus'), records.length ? '添加影片目录' : '选择第一个主机影片文件夹');
    const rows = records.map(r => {
      const line = el('div', '', 'setting-card row root-card');
      const failed = r.last_scan_summary?.status === 'failed';
      const lamp = el('i', '', 'dot ' + (failed ? 'failed' : r.is_available ? '' : 'offline'));
      const pill = el('span', failed ? '扫描失败' : r.is_available ? '在线' : '离线', 'status-pill');
      pill.prepend(lamp);
      const title = el('div', '', 'root-name');
      title.append(el('strong', r.name), pill);
      const info = el('div', '', 'root-info');
      const emblem = el('span', '', 'root-icon');
      emblem.append(icon('folder'));
      info.append(emblem, title, el('p', r.path, 'root-path'));
      const tools = el('div', '', 'row-controls');
      tools.append(
        btn('扫描此目录', () => scanRoot(r), '', 'refresh'),
        btn('改别名', () => renameRoot(r)),
        btn('移除', () => removeRoot(r), 'btn-danger')
      );
      const top = el('div', '', 'root-top');
      top.append(info, tools);
      line.append(top, scanSummary(r.last_scan_summary));
      return line;
    });
    roots.replaceChildren(...rows);
  }

  directories.append(roots);
  return safe(refreshRoots);
}

const reload = setupRoots();
document.addEventListener('roots-changed', () => {
  if (center.hidden) return;
  reload();
  if (!maintenance.hidden) safe(storage)();
});
function openSettings() {
  if (!closeInspector()) return;
  scroll = scrollY;
  library.hidden = true;
  center.hidden = false;
  scenes.firstElementChild.click();
  $('#back').focus();
  reload();
  emit('poll');
  return true;
}
$('#settings').onclick = $('#mobile-settings').onclick = openSettings;
export function chooseFirstRoot() {
  if (openSettings()) addRoot();
}
$('#back').onclick = () => {
  center.hidden = true;
  password.replaceChildren();
  library.hidden = false;
  window.scrollTo(0, scroll);
  ($('#settings').offsetWidth ? $('#settings') : $('#mobile-settings')).focus({ preventScroll: true });
};
