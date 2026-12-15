import { $, api, btn, copyText, dialog, el, promptDialog, safe, settingRow, time } from './ui.js';

const entry = $('#people');
const nameOf = p => p.name || '人物 ' + p.id;

function guidance(s) {
  const parts = ['模型目录 ' + s.model_dir];
  if (s.missing_deps.length) parts.push('请离线安装 requirements-face.txt 中的依赖，缺少 ' + s.missing_deps.join('、'));
  if (s.missing_models.length) parts.push('请手动放入 ' + s.missing_models.join('、'));
  if (s.ready) parts.push('离线环境已就绪');
  return parts.join('。');
}

export function faceSettings(setup, scanning, privacy) {
  const command = String.raw`.\.venv\Scripts\python -m pip install -r requirements-face.txt`;
  const environment = el('small', '正在检测环境…');
  const dependencies = el('div', '', 'face-checks');
  const models = el('div', '', 'face-checks');
  const directory = el('code');
  const copyDir = btn('复制模型目录', () => copyText(directory.textContent, '模型目录'), '', 'copy');
  copyDir.disabled = true;
  function check(label, missing) {
    const item = el('span', label + (missing ? ' · 缺少' : ' · 已检测到'));
    item.className = missing ? 'missing' : 'ready';
    return item;
  }
  setup.append(
    settingRow('在主机上准备依赖和模型', environment, btn('重新检测环境', () => refresh(), '', 'refresh')),
    dependencies,
    settingRow('在项目根目录执行安装命令', el('code', command),
      btn('复制安装命令', () => copyText(command, '安装命令'), '', 'copy')),
    settingRow('模型目录（默认 data/models/face）', directory, copyDir),
    el('small', '每种模型只放一个 ONNX 文件，* 表示版本号等后缀。'), models
  );
  const toggle = el('input', '', 'switch');
  toggle.type = 'checkbox';
  toggle.setAttribute('aria-label', '离线 AI 人脸分组');
  const threshold = el('input');
  threshold.type = 'range';
  threshold.min = 0;
  threshold.max = 1;
  threshold.step = .01;
  threshold.setAttribute('aria-label', '聚类相似度阈值');
  const value = el('output');
  threshold.oninput = () => { value.value = threshold.valueAsNumber.toFixed(2); };
  const progress = el('small', '', 'face-status');
  progress.setAttribute('role', 'status');
  const count = el('small');
  let timer, version = 0;
  const update = async (path, method, body) => {
    await api('faces/' + path, method, body);
    await refresh();
  };
  const scan = btn('开始扫描', () => update('scan', 'POST', {}), 'btn-primary');
  const stop = btn('停止扫描', () => update('cancel', 'POST'));
  const clear = btn('清空全部人脸索引与头像缓存', () => {
    if (confirm('永久删除所有人物、识别记录和头像？原影片将保留。')) return update('index', 'DELETE');
  }, 'btn-danger');
  const refresh = safe(async () => {
    const ticket = ++version;
    clearTimeout(timer);
    const s = await api('faces/status');
    if (ticket !== version) return;
    toggle.checked = s.enabled;
    toggle.disabled = copyDir.disabled = false;
    entry.hidden = !s.enabled;
    directory.textContent = s.model_dir;
    environment.textContent = s.ready ? '离线环境已就绪' : '请补齐下方缺少的项目，再重新检测。';
    dependencies.replaceChildren(...['onnxruntime', 'opencv-python-headless', 'numpy', 'ffmpeg']
      .map(name => check(name, s.missing_deps.includes(name))));
    models.replaceChildren(...[['YuNet', 'face_detection_yunet*.onnx'], ['SFace', 'face_recognition_sface*.onnx']]
      .map(([name, pattern]) => check(name + ' · ' + pattern, s.missing_models.includes(pattern))));
    threshold.disabled = s.running;
    threshold.value = s.similarity_threshold;
    threshold.oninput();
    const state = s.running ? '扫描中' : !s.total ? '空闲' : s.done === s.total ? '扫描完成' : '已停止';
    progress.textContent = state + ' · ' + s.done + '/' + s.total + ' 部 ' + (s.error || '');
    count.textContent = s.people_count + ' 位人物 · ' + s.faces_count + ' 张人脸';
    scan.disabled = !s.enabled || !s.ready || s.running;
    stop.disabled = !s.running;
    if (s.running) timer = setTimeout(refresh, 1000);
  });
  scan.disabled = stop.disabled = toggle.disabled = threshold.disabled = true;
  const configure = safe(async body => {
    // Ignore status requests started before this choice, including the tab refresh.
    ++version;
    clearTimeout(timer);
    toggle.disabled = threshold.disabled = true;
    try {
      await api('faces/config', 'PUT', body);
    } finally {
      await refresh();
    }
  });
  toggle.onchange = () => configure({ enabled: toggle.checked });
  threshold.onchange = () => configure({ similarity_threshold: threshold.valueAsNumber });
  scanning.append(
    settingRow('离线 AI 人脸分组', '默认关闭。开启后可手动扫描，照片和特征保存在主机上。', toggle),
    settingRow('聚类相似度阈值', '数值越高，归为同一人物的条件越严格。调整对后续识别和检索生效。', threshold, value),
    settingRow('增量扫描', progress, scan, stop)
  );
  privacy.append(
    settingRow('人物相册', count, btn('打开人物相册', () => album(null, null, refresh), '', 'people')),
    settingRow('隐私清理', '停止扫描并永久删除人物、识别记录和头像。原影片保留。', clear)
  );
  entry.onclick = safe(() => {
    if (document.body.classList.contains('drawer-open')) $('.close-nav').click();
    return album();
  });
  refresh();
  return refresh;
}

async function album(initial, beforePlay, onClose) {
  const d = dialog('人物');
  if (onClose) d.addEventListener('close', onClose, { once: true });
  d.className = 'people-album';
  const body = el('div');
  d.append(body);
  const status = await api('faces/status');
  if (!status.ready) body.append(el('p', guidance(status)));
  const content = el('section');
  body.append(content);
  let ticket = 0;

  function movies(rows) {
    for (const row of rows) {
      const play = async ts => {
        if (beforePlay && !await beforePlay()) return;
        d.close();
        const { playAppearance } = await import('./queue.js');
        return playAppearance(row.video_id, ts);
      };
      const line = el('div', '', 'face-actions');
      line.append(btn(row.filename, () => play(row.best_timestamp_sec), 'face-film'));
      for (const ts of row.appearances) line.append(btn(time(ts), () => play(ts)));
      content.append(line);
    }
    if (!rows.length) content.append(el('p', '暂无出场影片'));
  }

  async function detail(pid) {
    const current = ++ticket;
    const p = await api('people/' + pid);
    if (current !== ticket) return;
    const actions = el('div', '', 'face-actions');
    const patch = body => api('people/' + pid, 'PATCH', body);
    actions.append(btn('全部人物', grid), el('strong', nameOf(p)),
      btn('重命名', async () => {
        await promptDialog({ title: '重命名人物', label: '人物名称', value: p.name, action: '保存',
          submit: name => patch({ name: name.trim() }) });
        await detail(pid);
      }),
      btn(p.hidden ? '恢复人物' : '隐藏人物', async () => {
        await patch({ hidden: !p.hidden });
        grid();
      }),
      btn('按脸找同人', async () => {
        const rows = await api('faces/search', 'POST', { face_id: p.cover_face_id });
        content.replaceChildren(btn('返回人物', () => detail(pid)));
        movies(rows);
      }));
    content.replaceChildren(actions);
    movies(p.videos);
  }

  function grid() {
    const tools = el('div', '', 'face-actions');
    const search = el('input');
    search.type = 'search';
    search.placeholder = '搜索人物';
    const hidden = el('input');
    hidden.type = 'checkbox';
    const label = el('label', '显示隐藏人物');
    label.prepend(hidden);
    const cards = el('div', '', 'people-grid');
    const selected = new Map();
    const direction = el('small', '', 'merge-direction');
    direction.setAttribute('role', 'status');
    const merge = btn('合并人物', async () => {
      const [target_id, ...source_ids] = selected.keys();
      const sources = source_ids.map(id => selected.get(id)).join('、');
      if (!confirm('将「' + sources + '」并入「' + selected.get(target_id) + '」？')) return;
      await api('people/merge', 'POST', { target_id, source_ids });
      await detail(target_id);
    });
    function updateSelection() {
      const [target] = selected.keys();
      merge.disabled = selected.size < 2;
      direction.textContent = selected.size
        ? '合并到「' + selected.get(target) + '」 · 待并入 ' + (selected.size - 1) + ' 人'
        : '先勾选要保留的人物，再勾选要并入的人物';
      for (const card of cards.querySelectorAll('.face-card')) {
        const id = Number(card.dataset.person);
        const role = id === target ? 'target' : selected.has(id) ? 'source' : '';
        card.dataset.merge = role;
        card.querySelector('label span').textContent = role === 'target' ? '目标人物' : role ? '待并入' : '选择';
      }
    }
    const load = safe(async () => {
      const current = ++ticket;
      const rows = await api('people?' + new URLSearchParams({ q: search.value, include_hidden: hidden.checked }));
      if (current !== ticket) return;
      cards.replaceChildren();
      if (!rows.length) cards.append(el('p', '暂无人物。请在「设置 → AI 人脸分组」中扫描，或调整搜索条件。'));
      for (const p of rows) {
        const card = el('div', '', 'face-card');
        card.dataset.person = p.id;
        const image = el('img');
        image.alt = '';
        image.loading = 'lazy';
        image.src = '/api/faces/' + p.cover_face_id + '/thumb';
        const link = btn('', () => detail(p.id));
        link.append(image, el('strong', nameOf(p)), el('small', p.video_count + ' 部影片' + (p.hidden ? ' · 已隐藏' : '')));
        const check = el('input');
        check.type = 'checkbox';
        check.checked = selected.has(p.id);
        check.setAttribute('aria-label', '选择' + nameOf(p));
        check.onchange = () => {
          if (check.checked) selected.set(p.id, nameOf(p));
          else selected.delete(p.id);
          updateSelection();
        };
        const pick = el('label');
        pick.append(check, el('span'));
        card.append(link, pick);
        cards.append(card);
      }
      updateSelection();
    });
    updateSelection();
    search.oninput = hidden.onchange = load;
    tools.append(search, label, merge, direction);
    content.replaceChildren(tools, cards);
    load();
  }
  if (initial) await detail(initial);
  else grid();
}

document.addEventListener('details', safe(async ({ detail: { d, v, confirmDraft, release } }) => {
  if (entry.hidden || !d.classList.contains('player-info')) return;
  const rows = await api('videos/' + v.id + '/faces');
  if (!rows.length) return;
  const tags = el('div', '', 'face-actions');
  tags.append(el('strong', '本片人物'));
  for (const p of rows) tags.append(btn(nameOf(p), () => album(p.id, () => confirmDraft() && release())));
  d.querySelector('.annotations').append(tags);
}));
