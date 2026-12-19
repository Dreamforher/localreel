import { faceSettings } from './people.js';
import { backupPanel } from './transfers.js';
import { playbackSettings } from './playback-settings.js';
import { spriteSettings } from './sprites.js';
import { openDuplicates } from './duplicates.js';
import { icon } from './icons.js';
import { $, api, btn, change, copyText, dialog, el, emit, field, notify, promptDialog, safe, settingRow } from './ui.js';
import { chooseFolder } from './folder-picker.js';
import { nativeMpv } from './player-engine.js';
import { mpvStatus, closeToTray, isDesktop, pickFolder, getAutostart, setAutostart, onAutostartChanged } from './desktop.js';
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
    syncMonitoring();
    if (panel === playback && isDesktop) refreshMpv();
    if (panel === faces) refreshFaces();
    if (panel === security) {
      safe(network)(addresses, true);
      safe(passwordPanel)(password);
    }
    if (panel === maintenance) {
      loadScan();
      loadWatcher();
      safe(storage)();
      loadSprites();
    }
    window.scrollTo(0, 0);
  });
  tab.setAttribute('aria-controls', id);
  const badge = el('span', scope, 'scope');
  if (scope === '本机') badge.classList.add('local');
  tab.prepend(icon({ roots: 'folder', appearance: 'sun', playback: 'play', security: 'shield',
    faces: 'people', maintenance: 'drive' }[id]));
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
let refreshMpv;
if (isDesktop) {
  const box = card(playback, '桌面原生 mpv 引擎');
  const status = el('small');
  const toggle = el('input', '', 'switch');
  toggle.type = 'checkbox';
  toggle.setAttribute('aria-label', '首选原生 mpv 播放');
  toggle.onchange = () => { nativeMpv.preferred = toggle.checked; };
  box.append(settingRow('首选原生 mpv 播放', status, toggle));
  refreshMpv = async () => {
    toggle.disabled = true;
    status.textContent = '正在检测 mpv…';
    const info = await mpvStatus();
    toggle.disabled = !info.available;
    toggle.checked = !!info.available && nativeMpv.preferred;
    status.textContent = info.available ? 'mpv 可用 · 独立窗口播放，进度不会同步回片库。' :
      '未检测到 mpv。' + (info.hint || '请将 mpv.exe 放入数据目录的 bin 文件夹，或设置 MPV_PATH。');
  };
}
const security = scene('security', '局域网与安全');
const faces = scene('faces', 'AI 人脸分组');
const maintenance = scene('maintenance', '任务与存储维护');
preferences(card(appearance, '当前浏览器的显示设置'));
function savedSwitch(parent, title, description, request) {
  const input = el('input', '', 'switch');
  input.type = 'checkbox';
  input.disabled = true;
  input.setAttribute('aria-label', title);
  parent.append(settingRow(title, description, input));
  const update = safe(async value => {
    input.disabled = true;
    try {
      input.checked = await request(value);
    } catch (error) {
      if (value !== undefined) input.checked = !value;
      throw error;
    } finally {
      input.disabled = false;
    }
  });
  input.onchange = () => update(input.checked);
  return () => update();
}

function monitorTasks(box) {
  const activity = el('div', '正在读取任务…', 'task-activity');
  const list = el('div', '', 'task-list');
  box.append(activity, list);
  const rows = new Map();
  function addRow(task) {
    const row = el('div', '', 'task-row');
    row.dataset.task = task.id;
    const badge = el('span', '', 'task-state');
    const detail = el('span', '', 'task-detail');
    const meter = el('progress');
    meter.max = 100;
    meter.setAttribute('aria-label', task.name + '进度');
    const stop = btn('停止', async () => {
      stop.disabled = true;
      try {
        await api((task.id === 'face_setup' ? 'faces/setup' : task.id) + '/cancel', 'POST');
        notify('已请求停止' + task.name);
        emit('poll');
        await pollMonitor(refreshTasks);
      } finally {
        stop.disabled = false;
      }
    }, 'btn-danger');
    stop.setAttribute('aria-label', '停止' + task.name);
    row.append(el('strong', task.name), badge, detail, meter, stop);
    list.append(row);
    rows.set(task.id, { row, badge, detail, meter, stop });
  }
  return async () => {
    try {
      const data = await api('tasks/status');
      const slots = data.scheduler_claims.reduce((sum, claim) => sum + claim.count, 0);
      activity.textContent = (data.playback_active ? '播放中，低优先级任务正在让步' : '当前无播放活动') +
        ' · 占用 ' + slots + ' 个调度槽位';
      for (const task of data.tasks) {
        if (!rows.has(task.id)) addRow(task);
        const { row, badge, detail, meter, stop } = rows.get(task.id);
        row.classList.toggle('running', task.running);
        const yielding = data.playback_active && ['duplicates', 'faces', 'watcher'].includes(task.id);
        badge.textContent = task.running ? (yielding ? '播放让步中' : '运行中') : '空闲';
        const count = task.total ? task.done + '/' + task.total + ' · ' + task.progress + '%' : '';
        detail.textContent = [task.detail, count].filter(Boolean).join(' · ');
        meter.hidden = !task.running || !task.total;
        meter.value = task.progress;
        stop.hidden = !task.cancellable;
      }
    } catch (error) {
      activity.textContent = '任务状态同步失败，稍后重试 · ' + error.message;
    }
  };
}

const refreshTasks = monitorTasks(card(maintenance, '后台任务队列监控'));
const history = card(maintenance, '启动与播放记录');
const loadScan = savedSwitch(history, '启动自动扫描', '主机启动后在后台增量扫描所有片库目录。',
  async value => (await (value === undefined ? api('settings/preferences') :
    api('settings/preferences', 'PUT', { auto_scan_on_start: value }))).auto_scan_on_start);
const watchStatus = el('small');
const loadWatcher = savedSwitch(history, '目录自动监听', '新增/外部改动自动增量入库', async value => {
  const status = await (value === undefined ? api('watcher/status') :
    api('watcher/config', 'PUT', { enabled: value }));
  watchStatus.textContent = status.running
    ? '监听中 · 每 ' + status.interval_sec + ' 秒检查一次' +
      (status.last_scan_at ? ' · 最近补扫 ' + new Date(status.last_scan_at).toLocaleString() : '')
    : '监听已关闭';
  return status.enabled;
});
history.append(watchStatus);
history.append(settingRow('清除播放记录与断点', '保留收藏、标签、评分、备注和片单。',
  btn('清除播放记录', async () => {
    if (!confirm('清除全库播放记录与断点？')) return;
    if (!confirm('所有影片的播放次数、最近播放时间和断点都将重置，无法撤销。确认清除？')) return;
    await api('playback/clear-history', 'POST');
    change();
    notify('已清除播放记录与断点');
  })));
if (isDesktop) {
  savedSwitch(card(appearance, '窗口行为'), '关闭窗口时最小化到托盘',
    '默认关闭。关闭后点击右上角 × 将直接退出应用，开启后保留后台服务。',
    closeToTray)();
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
backupPanel(card(maintenance, '数据库备份与恢复'));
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

function hostLogs(panel) {
  const controls = el('div', '', 'log-controls');
  const level = el('select');
  level.setAttribute('aria-label', '日志级别');
  level.add(new Option('全部级别', ''));
  for (const name of ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']) level.add(new Option(name, name));
  const output = el('pre', '正在读取日志…', 'log-output');
  output.tabIndex = 0;
  output.setAttribute('aria-label', '主机日志内容');
  const error = el('small');
  let after = 0;
  let entries = [];
  const copy = btn('复制日志', () => copyText(output.textContent, '复制主机日志'));
  copy.disabled = true;
  const clear = btn('清空视图', () => {
    entries = [];
    render();
  });
  controls.append(level, clear, copy);
  panel.append(el('summary', '实时主机日志'), controls, error, output);
  level.onchange = render;
  panel.ontoggle = syncMonitoring;

  function render() {
    const follow = output.scrollHeight - output.scrollTop - output.clientHeight < 8;
    const lines = entries.filter(item => !level.value || item.level === level.value).map(item =>
      [new Date(item.ts).toLocaleTimeString(), item.level, item.logger, item.message].join('  '));
    copy.disabled = !lines.length;
    output.textContent = lines.join('\n') || '暂无符合条件的日志';
    if (follow) output.scrollTop = output.scrollHeight;
  }

  return async () => {
    try {
      const data = await api('logs?after=' + after + '&limit=300');
      error.textContent = '';
      if (data.next_after < after) entries = [];
      if (data.items.length || after !== data.next_after || !after) {
        entries = entries.concat(data.items).slice(-300);
        render();
      }
      after = data.next_after;
    } catch (e) {
      error.textContent = e.message;
    }
  };
}

const logs = el('details', '', 'setting-card host-logs');
maintenance.append(logs);
const refreshLogs = hostLogs(logs);
let monitorTimer;
const loading = new Set();
async function pollMonitor(refresh) {
  if (loading.has(refresh)) return;
  loading.add(refresh);
  try {
    await refresh();
  } finally {
    loading.delete(refresh);
  }
}

function syncMonitoring() {
  clearInterval(monitorTimer);
  if (center.hidden || maintenance.hidden || document.hidden) return;
  const tick = () => {
    pollMonitor(refreshTasks);
    if (logs.open) pollMonitor(refreshLogs);
  };
  tick();
  monitorTimer = setInterval(tick, 1500);
}
document.addEventListener('visibilitychange', syncMonitoring);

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
      alias.focus();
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

const facePreparation = card(faces, '步骤 1 · 离线环境与模型准备');
facePreparation.querySelector('h3').id = 'face-preparation';
facePreparation.setAttribute('role', 'region');
facePreparation.setAttribute('aria-labelledby', 'face-preparation');
const refreshFaces = faceSettings(
  facePreparation,
  card(faces, '步骤 2 · 开启模块与扫描'),
  card(faces, '步骤 3 · 人物相册与隐私清理')
);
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
  syncMonitoring();
  password.replaceChildren();
  library.hidden = false;
  window.scrollTo(0, scroll);
  ($('#settings').offsetWidth ? $('#settings') : $('#mobile-settings')).focus({ preventScroll: true });
};
