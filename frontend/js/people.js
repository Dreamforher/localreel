import { $, api, btn, change, copyText, dialog, el, notify, promptDialog, safe, settingRow, time } from './ui.js';
import { icon } from './icons.js';

const entry = $('#people');
const nameOf = p => p.name || '人物 ' + p.id;

function guidance(s) {
  const parts = ['模型目录 ' + s.model_dir];
  if (s.missing_deps.length) parts.push('请离线安装 requirements-face.txt 中的依赖，缺少 ' + s.missing_deps.join('、'));
  if (s.missing_models.length) parts.push('请手动放入 ' + s.missing_models.join('、'));
  if (s.ready) parts.push('离线环境已就绪');
  return parts.join('。');
}

function setupPanel() {
  const panel = el('div', '', 'face-setup-panel');
  const steps = el('ol', '', 'face-setup-steps');
  const metrics = el('strong');
  const bar = el('progress');
  bar.max = 100;
  bar.setAttribute('aria-label', '环境配置进度');
  const logs = el('pre', '', 'face-setup-logs');
  logs.setAttribute('aria-label', '配置日志');
  logs.tabIndex = 0;
  panel.append(metrics, bar, steps, logs);
  panel.hidden = true;
  const states = {
    pending: ['clock', '待执行'], running: ['refresh', '进行中'], done: ['check', '已完成'],
    skipped: ['minus', '已跳过'], failed: ['close', '失败'],
  };
  const pad = n => String(n).padStart(2, '0');

  function render(job) {
    panel.hidden = job.stage === 'idle';
    if (panel.hidden) return;
    bar.value = job.progress;
    const seconds = Math.floor(job.elapsed_sec);
    metrics.textContent = job.progress + '% · 已用时 ' + pad(Math.floor(seconds / 60)) + ':' + pad(seconds % 60);
    job.steps.forEach(({ label, status, detail }, i) => {
      let row = steps.children[i];
      if (!row) {
        row = el('li');
        row.append(el('span'), el('span', label), el('span'));
        steps.append(row);
      }
      if (row.dataset.status !== status) {
        const [glyph, text] = states[status];
        row.dataset.status = status;
        row.classList.toggle('is-spinning', status === 'running');
        const mark = row.firstElementChild;
        mark.replaceChildren(icon(glyph));
        mark.setAttribute('role', 'img');
        mark.setAttribute('aria-label', text);
        mark.title = text;
      }
      row.lastElementChild.textContent = detail;
    });
    logs.hidden = !job.logs.length;
    const output = job.logs.join('\n');
    if (logs.textContent !== output || !logs.clientHeight) {
      logs.textContent = output;
      logs.scrollTop = logs.scrollHeight;
    }
  }
  return { panel, render };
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
  let checking = false, configuring = false, starting = false;
  const recheck = btn('重新检测环境', async () => {
    checking = recheck.disabled = install.disabled = true;
    recheck.classList.add('is-spinning');
    recheck.setAttribute('aria-busy', 'true');
    const minimum = new Promise(resolve => setTimeout(resolve, 450));
    try {
      const s = await refresh();
      await minimum;
      if (!s) return;
      const missing = [...s.missing_deps, ...missingModels(s)];
      notify(s.ready ? '环境检测完成，依赖与模型已就绪' :
        '检测完成，仍缺少 ' + missing.join('、') + (automatic.hidden ? '，请手动安装' : '，可点击「' + install.textContent + '」'));
    } finally {
      await minimum;
      checking = false;
      install.disabled = recheck.disabled = configuring;
      recheck.classList.remove('is-spinning');
      recheck.removeAttribute('aria-busy');
    }
  }, '', 'refresh');
  const install = btn('一键下载并配置', async () => {
    starting = install.disabled = recheck.disabled = true;
    ++version;
    clearTimeout(timer);
    try {
      const job = await api('faces/setup', 'POST', {});
      configuring = true;
      activity.render(job);
      install.hidden = true;
      cancelSetup.hidden = false;
      setupStatus.classList.remove('error');
      setupStatus.textContent = job.message;
    } catch (error) {
      setupStatus.textContent = error.message;
      setupStatus.classList.add('error');
      install.textContent = '重试配置';
      throw error;
    } finally {
      starting = false;
      install.disabled = recheck.disabled = configuring;
    }
    await refresh();
  }, 'btn-primary');
  const setupStatus = el('small', '', 'face-setup-status');
  setupStatus.setAttribute('role', 'status');
  const activity = setupPanel();
  const cancelSetup = btn('取消配置', async () => {
    cancelSetup.disabled = true;
    try {
      await api('faces/setup/cancel', 'POST');
    } finally {
      await refresh();
      cancelSetup.disabled = false;
    }
  }, 'btn-danger');
  const automatic = settingRow('自动配置', '仅点击后联网安装缺少的依赖或下载模型。影片和人脸数据留在主机上。', install, cancelSetup);
  automatic.hidden = cancelSetup.hidden = true;
  const manual = el('details');
  manual.append(
    el('summary', '手动离线配置'),
    settingRow('在项目根目录执行安装命令', el('code', command),
      btn('复制安装命令', () => copyText(command, '安装命令'), '', 'copy')),
    settingRow('模型目录（默认 data/models/face）', directory, copyDir),
    el('small', '每种模型只放一个 ONNX 文件，* 表示版本号等后缀。放好后请再次检测。')
  );
  setup.append(settingRow('在主机上准备依赖和模型', environment, recheck),
    dependencies, models, automatic, setupStatus, activity.panel, manual);
  const modelNames = [['YuNet', 'face_detection_yunet*.onnx'], ['SFace', 'face_recognition_sface*.onnx']];
  const missingModels = s => modelNames.filter(([, pattern]) => s.missing_models.includes(pattern)).map(([name]) => name);

  function showSetup(s) {
    const job = s.setup;
    const finished = configuring && !job.running;
    configuring = job.running;
    const deps = s.missing_deps.some(name => name !== 'ffmpeg');
    const files = s.missing_models.length > 0;
    const failed = job.stage === 'failed' && !s.ready;
    automatic.hidden = !configuring && !deps && !files && !failed;
    install.hidden = configuring;
    cancelSetup.hidden = !configuring;
    recheck.disabled = install.disabled = checking || starting || configuring;
    install.textContent = failed ? '重试配置' :
      !deps ? '一键下载模型' : files ? '一键安装依赖并下载模型' : '一键下载并配置';
    activity.render(job);
    setupStatus.classList.toggle('error', failed);
    setupStatus.textContent = configuring || job.stage === 'cancelled' ? job.message :
      failed ? job.error : s.missing_deps.includes('ffmpeg') ? '请另行安装 FFmpeg 并添加到 PATH。' :
      job.stage === 'done' && s.ready ? '配置完成' : '';
    if (finished) notify(job.stage === 'done' && s.ready ? '配置完成，依赖与模型已就绪' : job.error || job.message);
  }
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
  const regroup = btn('按当前阈值重新聚类', async () => {
    regroup.disabled = threshold.disabled = scan.disabled = true;
    try {
      const result = await api('faces/recluster', 'POST');
      notify('已按阈值 ' + result.threshold.toFixed(2) + ' 重新聚类，共 ' + result.people_count + ' 位人物');
    } finally {
      await refresh();
    }
  }, '', 'refresh');
  const clear = btn('清空全部人脸索引与头像缓存', () => {
    if (confirm('永久删除所有人物、识别记录和头像？原影片将保留。')) return update('index', 'DELETE');
  }, 'btn-danger');
  const refresh = safe(async () => {
    const ticket = ++version;
    clearTimeout(timer);
    let s;
    try {
      s = await api('faces/status');
    } catch (error) {
      if (ticket !== version) return;
      if (!configuring) throw error;
      setupStatus.textContent = '暂时无法获取配置进度，正在重试…';
      timer = setTimeout(refresh, 2000);
      return;
    }
    if (ticket !== version) return;
    showSetup(s);
    toggle.checked = s.enabled;
    copyDir.disabled = false;
    toggle.disabled = !s.enabled && (!s.ready || configuring);
    entry.hidden = !s.enabled;
    directory.textContent = s.model_dir;
    environment.textContent = (configuring ? '正在配置离线环境' : s.ready ? '离线环境已就绪' :
      s.missing_deps.length || s.missing_models.length ? '请补齐下方缺少的项目' : '请检查模型是否可加载') +
      ' · 上次检测时间 ' + new Date(s.setup.checked_at).toLocaleString();
    dependencies.replaceChildren(...['onnxruntime', 'opencv-python-headless', 'numpy', 'ffmpeg']
      .map(name => check(name, s.missing_deps.includes(name))));
    models.replaceChildren(...modelNames
      .map(([name, pattern]) => check(name + ' · ' + pattern, s.missing_models.includes(pattern))));
    threshold.disabled = s.running || configuring;
    regroup.disabled = threshold.disabled || !s.faces_count;
    threshold.value = s.similarity_threshold;
    threshold.oninput();
    const state = s.running ? '扫描中' : !s.total ? '空闲' : s.done === s.total ? '扫描完成' : '已停止';
    progress.textContent = state + ' · ' + s.done + '/' + s.total + ' 部 ' + (s.error || '');
    count.textContent = s.people_count + ' 位人物 · ' + s.faces_count + ' 张人脸';
    scan.disabled = !s.enabled || !s.ready || s.running || configuring;
    stop.disabled = !s.running;
    if (configuring || s.running) timer = setTimeout(refresh, configuring ? 500 : 1000);
    return s;
  });
  scan.disabled = stop.disabled = toggle.disabled = threshold.disabled = regroup.disabled = true;
  const configure = safe(async body => {
    // Ignore status requests started before this choice, including the tab refresh.
    ++version;
    clearTimeout(timer);
    toggle.disabled = threshold.disabled = regroup.disabled = true;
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
    settingRow('聚类相似度阈值', '数值越高，归为同一人物的条件越严格。复用已提取特征秒级重分组，无需重新扫描，保留已命名、星标、隐藏和手工合并的人物。', threshold, value, regroup),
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

function starButton(p, refresh) {
  const star = btn('', async () => {
    star.disabled = true;
    try {
      await api('people/' + p.id, 'PATCH', { starred: !p.starred });
      await refresh();
    } finally {
      star.disabled = false;
    }
  }, 'person-star', 'star');
  star.title = p.starred ? '取消星标置顶' : '星标置顶';
  star.setAttribute('aria-label', star.title + ' · ' + nameOf(p));
  star.setAttribute('aria-pressed', String(Boolean(p.starred)));
  return star;
}

async function tagPeople(person_ids) {
  let pending = false;
  const d = dialog('添加到标签', () => { if (!pending) d.close(); });
  d.className = 'people-tags';
  const common = el('div', '正在加载常用标签…', 'face-actions');
  const selected = new Set();
  const custom = el('input');
  custom.placeholder = '新标签，可用逗号分隔';
  custom.setAttribute('aria-label', '自定义标签');
  const names = el('input');
  names.type = 'checkbox';
  const label = el('label', '按已命名人物的姓名各自生成标签');
  label.prepend(names);
  const tags = () => custom.value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
  function update() {
    save.disabled = pending || !(selected.size || names.checked || tags().length);
  }
  const save = btn('确认添加', async () => {
    pending = true;
    update();
    try {
      const result = await api('people/batch-tag', 'POST', {
        person_ids, tag_names: [...selected, ...tags()], as_person_name: names.checked,
      });
      d.close();
      change();
      notify(result.videos_count ? '已为 ' + result.videos_count + ' 部影片添加标签' :
        '新增标签涉及 0 部影片，请检查人物姓名或已有标签');
    } finally {
      pending = false;
      update();
    }
  }, 'btn-primary');
  custom.oninput = names.onchange = update;
  update();
  const actions = el('div', '', 'dialog-actions');
  actions.append(save);
  d.append(el('strong', '常用标签'), common, custom, label, actions);
  let rows;
  try {
    rows = await api('tags?sort=count');
  } catch {
    common.textContent = '常用标签加载失败，仍可输入标签或使用人物姓名';
    return;
  }
  common.textContent = rows.length ? '' : '暂无常用标签';
  for (const { name } of rows.slice(0, 20)) {
    const choice = btn(name, () => {
      if (!selected.delete(name)) selected.add(name);
      choice.setAttribute('aria-pressed', String(selected.has(name)));
      update();
    });
    choice.setAttribute('aria-pressed', 'false');
    common.append(choice);
  }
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
  let opening = false;

  function movies(rows) {
    for (const row of rows) {
      const play = async (event, ts) => {
        if (opening || !d.open) return;
        opening = true;
        try {
          // ui.dialog suspends the focused parent until the player closes.
          event.currentTarget.focus({ preventScroll: true });
          const { playAppearance } = await import('./queue.js');
          if (!d.open) return;
          if (beforePlay) {
            if (!await beforePlay()) return;
            d.close();
          }
          await playAppearance(row.video_id, ts);
        } finally {
          opening = false;
        }
      };
      const line = el('div', '', 'face-actions');
      line.append(btn(row.filename, e => play(e, row.best_timestamp_sec), 'face-film'));
      for (const ts of row.appearances) line.append(btn(time(ts), e => play(e, ts)));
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
      starButton(p, () => detail(pid)), btn('添加到标签', () => tagPeople([pid])),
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
    const tag = btn('添加到标签', () => tagPeople([...selected.keys()]));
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
      tag.disabled = !selected.size;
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
        card.append(link, pick, starButton(p, load));
        cards.append(card);
      }
      updateSelection();
    });
    updateSelection();
    search.oninput = hidden.onchange = load;
    tools.append(search, label, tag, merge, direction);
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
