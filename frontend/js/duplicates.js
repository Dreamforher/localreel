import { $, api, btn, bytes, change, dialog, el, emit, notify, safe, state, time } from './ui.js';
import { closeInspector } from './inspector.js';
import { syncPlaylists } from './playlists.js';
import { linkedPreviews } from './sprites.js';
import { syncSelect } from './select-menu.js';

const stages = {
  idle: '等待检测', size: '核对文件', partial: '抽样校验', full: '完整校验',
  verify: '复核文件', sprites: '读取雪碧图', visual: '比对画面', done: '检测完成', cancelled: '已停止', failed: '检测失败',
};

function check(text, type = 'checkbox') {
  const wrap = el('label', text);
  const input = el('input');
  input.type = type;
  wrap.prepend(input);
  return [wrap, input];
}

function dropdown(title, options) {
  const select = el('select');
  select.setAttribute('aria-label', title);
  for (const [value, text] of options) select.append(new Option(text, value));
  return select;
}

function conflict(label, selected, key, fallback, title) {
  const candidates = selected.filter(v => v[key]);
  if (new Set(candidates.map(v => v[key])).size < 2) return null;
  const wrap = el('label', label);
  const options = [[fallback, title], ...candidates.map(v =>
    [v.id, v.filename + ' · ' + String(v[key]).slice(0, 36)])];
  const select = dropdown(label, options);
  select.name = key;
  wrap.append(select);
  return wrap;
}

function comparison(group, submit, ignore) {
  let keep = group.recommended_keep_id;
  const cards = el('div', '', 'dup-cards');
  const choices = el('div', '', 'dup-choices');
  const conflicts = el('div', '', 'dup-conflicts');
  const controls = new Map();
  const copies = group.copies;
  const visual = group.type === 'visual';
  const action = btn('合并元数据并移入回收站', async () => {
    const choice = key => {
      const value = conflicts.querySelector('[name="' + key + '"]')?.value;
      return Number(value) || value || 'keep';
    };
    await submit({ baseline: group.baseline, keep_id: keep, trash_ids: checkedIds(), mode: group.type, merge_metadata: true,
      note_choice: choice('notes'), rating_choice: choice('rating') });
  }, 'btn-primary', 'trash');

  function checkedIds() {
    return copies.filter(v => controls.get(v.id).trash.checked).map(v => v.id);
  }

  function update(reset = false) {
    const links = new Set();
    const primary = copies.find(v => v.id === keep);
    for (const v of copies) {
      const { card, trash, radio } = controls.get(v.id);
      radio.checked = v.id === keep;
      card.classList.toggle('dup-keep', radio.checked);
      trash.disabled = radio.checked || !!(v.hardlink_group && v.hardlink_group === primary.hardlink_group);
      if (trash.disabled) trash.checked = false;
      else if (reset && !visual) {
        trash.checked = !links.has(v.hardlink_group);
        if (v.hardlink_group) links.add(v.hardlink_group);
      }
    }
    const ids = checkedIds();
    action.disabled = !ids.length;
    const selected = [primary, ...copies.filter(v => ids.includes(v.id))];
    const previous = new Map([...conflicts.querySelectorAll('select')].map(s => [s.name, s.value]));
    conflicts.replaceChildren(...[
      conflict('备注冲突', selected, 'notes', 'merge', '合并全部备注'),
      conflict('评分冲突', selected, 'rating', 'max', '保留最高评分'),
    ].filter(Boolean));
    for (const select of conflicts.querySelectorAll('select')) {
      const value = previous.get(select.name);
      if ([...select.options].some(o => o.value === value)) select.value = value;
    }
  }

  const pixels = v => v.width * v.height;
  const metrics = [
    ['分辨率', pixels, v => pixels(v) ? v.width + '×' + v.height : '未知'],
    ['码率', v => v.bitrate, v => v.bitrate ? '约 ' + (v.bitrate / 1e6).toFixed(2) + ' Mb/s' : '未知'],
    ['文件大小', v => v.size, v => bytes(v.size)],
    ['收藏', v => Number(v.favorite), v => v.favorite ? '已收藏' : '未收藏'],
    ['评分', v => Number(!!v.rating), v => v.rating ? v.rating + ' 星' : '未评分'],
    ['标签', v => v.tags.length, v => v.tags.map(t => '# ' + t).join('  ') || '无标签'],
    ['备注', v => Number(!!v.notes), v => v.notes || '无备注'],
    ['播放', null, v => v.play_count + ' 次'],
  ].map(([label, read, format]) => {
    const values = read ? copies.map(read).filter(Number.isFinite) : [];
    return { label, read, format, best: new Set(values).size > 1 ? Math.max(...values) : null };
  });
  cards.style.setProperty('--comparison-rows', metrics.length);

  for (const v of copies) {
    const card = el('section', '', 'dup-card');
    const preview = btn('', () => emit('preview-video', v.id), 'dup-preview');
    preview.setAttribute('aria-label', '播放 ' + v.filename);
    if (v.thumb_status === 'ready' && !$('#conceal').checked) {
      const img = el('img');
      img.alt = '';
      img.src = '/api/videos/' + v.id + '/thumb?v=' + v.cover_version;
      preview.append(img);
    } else {
      preview.append(el('span', $('#conceal').checked ? '已隐藏封面' : '暂无封面'));
    }
    preview.append(el('span', '▶ 试播 · ' + (v.duration ? time(v.duration) : '时长未知'), 'dup-play'));
    const specs = el('div', '', 'dup-specs');
    for (const { label, read, format, best } of metrics) {
      const higher = best !== null && read(v) === best;
      const row = el('div', '', higher ? 'dup-better' : '');
      row.append(el('small', label), el('span', (higher ? '↑ ' : '') + format(v),
        label === '备注' ? 'dup-notes' : ''));
      specs.append(row);
    }
    const [keepLabel, radio] = check('保留', 'radio');
    const [trashLabel, trash] = check('移入回收站');
    radio.name = 'duplicate-keep';
    radio.setAttribute('aria-label', '保留 ' + v.filename);
    trash.setAttribute('aria-label', '移入回收站 ' + v.filename);
    radio.onchange = () => { keep = v.id; update(true); };
    trash.onchange = () => {
      if (v.hardlink_group && trash.checked) {
        for (const other of copies) {
          if (other !== v && other.hardlink_group === v.hardlink_group) controls.get(other.id).trash.checked = false;
        }
      }
      update();
    };
    controls.set(v.id, { card, radio, trash });
    const pick = el('div', '', 'dup-pick');
    pick.append(keepLabel, trashLabel);
    const title = el('strong', v.filename);
    if (v.id === group.recommended_keep_id) {
      title.append(el('span', '推荐保留', 'dup-badge'));
    }
    card.append(preview, title, el('small', v.root_name + ' / ' + v.rel_path), specs);
    if (v.hardlink_group) card.append(el('small', '硬链接 · 共用存储，不重复计入空间'));
    card.append(pick);
    cards.append(card);
  }
  if (!$('#conceal').checked) linkedPreviews(cards.querySelectorAll('.dup-preview'), copies);
  choices.append(conflicts, action,
    btn('标记为非重复', () => ignore('not_duplicate')),
    btn('保留不同版本（不再提示）', () => ignore('different_version')));
  update(true);
  const view = el('div', '', 'dup-review');
  if (visual) view.append(el('strong', '画面相似仅供参考，请先试播并逐对确认。', 'dup-warning'));
  view.append(cards, choices);
  return view;
}

export async function openDuplicates() {
  // The toolbar is interactive before the initial tree request has settled.
  const roots = state.tree.length ? state.tree : await api('folders/tree');
  if (!closeInspector()) return;
  if (!$('#scrim').hidden) $('.close-nav').click();
  let pending = false;
  const box = dialog('重复影片', () => { if (!pending) box.close(); });
  box.className = 'dup-dialog';
  const tools = el('div', '', 'dup-tools');
  const mode = dropdown('扫描模式', [['exact', '极速精确（推荐）'], ['visual', '精确 + 画面相似（实验）']]);
  mode.dataset.segments = '';
  const [label, cross] = check('仅跨根目录重复');
  const preferred = dropdown('偏好保留目录', [['', '按已有资料推荐'],
    ...roots.map(r => [r.id, '优先保留 · ' + r.name])]);
  preferred.value = localStorage.getItem('duplicateRoot') || '';
  if (preferred.selectedIndex < 0) preferred.selectedIndex = 0;
  const start = btn('开始检测', () => poll('scan'), 'btn-primary', 'search');
  const stop = btn('停止', () => poll('cancel'));
  const meter = el('progress');
  meter.setAttribute('aria-label', '检测进度');
  const summary = el('div', '', 'dup-summary');
  summary.setAttribute('role', 'status');
  const body = el('div', '', 'dup-body');
  const hint = el('small', '仅合并所选副本的标签、收藏、片单、评分与备注。文件移入各自根目录的 .trash，软删不立即释放磁盘空间，永久清理后相关批次无法撤销。');
  tools.append(mode, label, start, stop);
  const info = el('div', '', 'dup-info');
  info.append(summary, preferred);
  const review = el('div', '', 'dup-results');
  review.append(tools, meter, info, body, hint);
  const history = el('div', '', 'dup-history');
  history.hidden = true;
  const tabs = el('div', '', 'dup-tabs');
  const reviewButton = btn('检测与合并', () => switchView(false), '', 'copies');
  const historyButton = btn('最近清理记录', () => switchView(true), '', 'clock');
  reviewButton.setAttribute('aria-pressed', 'true');
  historyButton.setAttribute('aria-pressed', 'false');
  tabs.append(reviewButton, historyButton, btn('已忽略列表', async () => {
    const list = dialog('已忽略列表');
    list.className = 'ignore-list';
    async function refresh() {
      const records = await api('duplicates/ignores');
      entries.replaceChildren();
      if (!records.length) entries.append(el('p', '暂无忽略记录'));
      for (const record of records) {
        const row = el('section', '', 'dup-record');
        row.append(el('strong', record.reason === 'different_version' ? '保留不同版本' : '非重复'),
          el('small', new Date(record.created_at).toLocaleString()),
          el('p', record.path_a), el('p', record.path_b), btn('取消忽略', async () => {
            await api('duplicates/ignores/' + record.id, 'DELETE');
            await refresh();
            await load();
          }));
        entries.append(row);
      }
    }
    const entries = el('div');
    list.append(entries);
    await refresh();
  }));
  box.append(tabs, review, history);

  async function switchView(showHistory) {
    review.hidden = showHistory;
    history.hidden = !showHistory;
    historyButton.setAttribute('aria-pressed', String(showHistory));
    reviewButton.setAttribute('aria-pressed', String(!showHistory));
    if (showHistory) await loadHistory();
    else await poll();
  }

  let historyRequest = 0;
  async function loadHistory() {
    const ticket = ++historyRequest;
    history.replaceChildren(el('small', '正在加载清理记录…'));
    let records;
    try {
      records = await api('duplicates/history');
    } catch (error) {
      if (ticket !== historyRequest || !box.open) return;
      const message = el('p', '无法加载清理记录：' + error.message);
      message.setAttribute('role', 'alert');
      history.replaceChildren(message, btn('重试', loadHistory));
      return;
    }
    if (ticket !== historyRequest || !box.open) return;
    history.replaceChildren(el('small', '最近 100 次清理 · 若文件、资料或片单已变动，撤销将停止并提示冲突。'));
    if (!records.length) history.append(el('div', '暂无清理记录', 'dup-empty'));
    for (const record of records) {
      const row = el('section', '', 'dup-record');
      const details = el('div');
      const timestamp = new Date(record.created_at).toLocaleString();
      details.append(el('small', timestamp + ' · 移入回收站 ' + record.trash_count + ' 部'),
        el('strong', '保留 · ' + record.keep_filename), el('small', record.trash_filenames.join('、')));
      row.append(details);
      if (record.state !== 'available') {
        const done = el('span', record.state === 'expired' ? '已失效' : '已撤销', 'dup-done');
        if (record.undone_at) done.title = new Date(record.undone_at).toLocaleString();
        row.append(done);
      } else {
        const error = el('small', '', 'field-error');
        error.setAttribute('role', 'alert');
        details.append(error);
        row.append(btn('撤销本次合并', async () => {
          if (pending || !confirm('撤销「' + record.keep_filename + '」的合并？将还原 ' + record.trash_count +
              ' 个文件及合并前的标签、收藏、评分、备注和片单顺序。')) return;
          pending = box.inert = true;
          error.textContent = '';
          try {
            await api('duplicates/undo/' + record.batch_id, 'POST');
            change();
            await Promise.all([loadHistory(), syncPlaylists()]);
            emit('poll');
            notify('已撤销合并，文件与资料已还原');
          } catch (e) {
            if (e.status !== 409) throw e;
            error.textContent = e.message;
          } finally {
            pending = box.inert = false;
          }
        }, '', 'restore'));
      }
      history.append(row);
    }
  }

  let timer, version = 0, current = 0;
  let status;
  box.addEventListener('close', () => { clearTimeout(timer); version++; });

  async function submit(payload) {
    if (pending) return;
    pending = true;
    box.inert = true;
    try {
      const result = await api('duplicates/resolve', 'POST', payload);
      notify(result.message);
      change();
      emit('poll');
      await poll();
    } catch (error) {
      if (error.status === 409) await load();
      throw error;
    } finally {
      pending = false;
      box.inert = false;
    }
  }

  async function load(feedback = false) {
    const ticket = ++version;
    const params = new URLSearchParams({ cross_root_only: cross.checked });
    if (preferred.value) params.set('preferred_root_id', preferred.value);
    const result = await api('duplicates/results?' + params);
    if (ticket !== version || !box.open) return;
    const groups = result.groups;
    if (feedback) {
      const hits = groups.filter(g => g.copies.some(v => String(v.root_id) === preferred.value)).length;
      notify(!preferred.value ? '已恢复默认推荐' : hits ? '已按所选目录更新推荐，命中 ' + hits + ' 组' :
        '当前结果中没有所选目录的影片');
    }
    const visual = groups.filter(g => g.type === 'visual').length;
    const links = groups.reduce((n, g) => n + g.hardlink_groups, 0);
    summary.textContent = [stages[status.stage], '精确 ' + (groups.length - visual) + ' 组',
      '相似 ' + visual + ' 组', '账面冗余 ' + bytes(result.redundant_bytes), '硬链接 ' + links + ' 组',
      result.truncated && '相似检测达到上限，仅显示部分结果',
      status.mode === 'visual' && '雪碧图未覆盖 ' + result.uncovered_count + ' 部',
      status.changed_count > 0 && '变动或不可读 ' + status.changed_count + ' 部'].filter(Boolean).join(' · ');
    if (!groups.length) {
      const message = status.error || ({ idle: '开始检测，先按文件大小筛选，再逐步核对内容。',
        cancelled: '已停止检测，可重新开始。' }[status.stage] || '当前条件下没有重复影片');
      body.replaceChildren(el('div', message, 'dup-empty'));
      return;
    }
    const list = el('div', '', 'dup-list');
    list.setAttribute('aria-label', '检测分组');
    const detail = el('div', '', 'dup-detail');
    function show(i) {
      current = i;
      for (const b of list.children) b.removeAttribute('aria-current');
      list.children[i].setAttribute('aria-current', 'true');
      detail.replaceChildren(comparison(groups[i], submit, async reason => {
        const group = groups[i];
        if (!confirm('对整组 ' + group.copies.length + ' 部影片不再提示？可在已忽略列表恢复。')) return;
        await api('duplicates/ignore', 'POST', { video_ids: group.copies.map(v => v.id), reason });
        await load();
      }));
    }
    groups.forEach((group, i) => {
      const type = group.type === 'visual' ? '相似 ' + Math.round(group.similarity * 100) + '%' :
        group.redundant_bytes ? '精确 · ' + bytes(group.redundant_bytes) : '硬链接';
      const b = btn('', () => show(i));
      b.append(el('strong', type + ' · ' + group.copies.length + ' 部'), el('small', group.copies[0].filename));
      list.append(b);
    });
    body.replaceChildren(list, detail);
    show(Math.min(current, groups.length - 1));
  }

  async function poll(action) {
    clearTimeout(timer);
    const ticket = ++version;
    if (action === 'scan') start.disabled = true;
    if (action === 'cancel') stop.disabled = true;
    try {
      const options = { mode: mode.value, cross_root_only: cross.checked };
      const first = !status;
      const next = action ? await api('duplicates/' + action, 'POST', action === 'scan' ? options : undefined) :
        await api('duplicates/status');
      if (ticket !== version || !box.open) return;
      status = next;
      start.disabled = status.running;
      stop.disabled = !status.running;
      if (first || status.running) {
        mode.value = status.mode;
        cross.checked = status.cross_root_only;
        syncSelect(mode);
      }
      mode.disabled = cross.disabled = preferred.disabled = status.running;
      meter.max = Math.max(1, status.total);
      meter.value = status.stage === 'done' ? meter.max : status.done;
      if (!status.running) return await load();
      current = 0;
      summary.textContent = stages[status.stage] + ' · ' + status.done + ' / ' + status.total +
        ' · 精确 ' + status.exact_groups + ' 组 · 相似 ' + status.visual_groups + ' 组';
      body.replaceChildren(el('div', '正在检测，关闭工作台后仍会在后台继续。', 'dup-empty'));
      timer = setTimeout(safe(() => poll()), 400);
    } catch (error) {
      if (ticket !== version || !box.open) return;
      start.disabled = !!status?.running;
      stop.disabled = !status?.running;
      if (status?.running || error.status === 409) timer = setTimeout(safe(() => poll()), 1200);
      throw error;
    }
  }
  preferred.onchange = safe(() => {
    localStorage.setItem('duplicateRoot', preferred.value);
    return load(true);
  });
  cross.onchange = safe(() => { current = 0; return load(); });
  stop.disabled = true;
  await poll();
}

$('#duplicates').onclick = safe(openDuplicates);
