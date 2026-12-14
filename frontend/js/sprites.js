import { $, api, btn, bytes, el, notify, safe, settingRow } from './ui.js';

const desktop = matchMedia('(hover: hover) and (pointer: fine)');
const allowed = () => desktop.matches && !$('#conceal').checked;

// A hover owns at most one decoded sheet. Ignore late responses after leave,
// including a settings change while metadata or the image is in flight.
function preview(id, host, card) {
  let ticket = 0;
  let started = false;
  let sheet, meta, canvas, fraction, seconds, last;
  const visible = () => host.isConnected && (card ? allowed() : !host.hidden);

  function draw() {
    if (!canvas || !visible()) return;
    const { pts, cols, frame_w: width, frame_h: height } = meta;
    const index = pts.reduce((best, t, i) =>
      Math.abs(t - seconds) < Math.abs(pts[best] - seconds) ? i : best, 0);
    if (last !== index) {
      canvas.getContext('2d').drawImage(sheet, index % cols * width, Math.floor(index / cols) * height,
        width, height, 0, 0, width, height);
      canvas.dataset.frame = last = index;
    }
    if (card) host.style.setProperty('--sprite-progress', fraction * 100 + '%');
  }

  async function load(current) {
    const result = await api('videos/' + id + '/sprite/meta');
    if (!result.ready || current !== ticket || !visible()) return;
    const img = new Image();
    img.src = result.url;
    await img.decode();
    if (current !== ticket || !visible()) return;
    sheet = img;
    meta = result;
    canvas = el('canvas', '', 'sprite-preview');
    canvas.width = result.frame_w;
    canvas.height = result.frame_h;
    canvas.setAttribute('aria-hidden', 'true');
    host.prepend(canvas);
    draw();
  }

  function clear() {
    ticket++;
    started = false;
    canvas?.remove();
    canvas = sheet = meta = last = null;
    host.style.removeProperty('--sprite-progress');
  }
  function show(ratio, duration) {
    if (!visible() || !duration) return clear();
    fraction = ratio;
    seconds = ratio * duration;
    if (started) return draw();
    started = true;
    // Missing or expired previews simply leave the original cover/time visible.
    load(++ticket).catch(() => {});
  }
  return { show, clear };
}

let hovered;
function clearCard() {
  hovered?.clear();
  hovered = null;
}
desktop.addEventListener('change', clearCard);
document.addEventListener('change', event => {
  if (event.target.matches('#conceal,[data-pref=conceal]')) clearCard();
});

export function cardPreview(cover, v) {
  if (!v.is_available) return;
  const frames = preview(v.id, cover, true);
  cover.addEventListener('pointermove', e => {
    if (!allowed() || e.pointerType !== 'mouse' || e.buttons) return;
    if (hovered !== frames) clearCard();
    hovered = frames;
    const rect = cover.getBoundingClientRect();
    frames.show(Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width)), v.duration_sec);
  });
  cover.addEventListener('pointerleave', () => { if (frames === hovered) clearCard(); });
}

export function linkedPreviews(hosts, copies) {
  const frames = copies.map((v, i) => preview(v.id, hosts[i], true));
  const group = { clear: () => frames.forEach(item => item.clear()) };
  for (const host of hosts) {
    host.addEventListener('pointermove', event => {
      if (!allowed() || event.pointerType !== 'mouse' || event.buttons) return;
      if (hovered !== group) clearCard();
      hovered = group;
      const rect = host.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      frames.forEach((item, i) => item.show(ratio, copies[i].duration));
    });
    host.addEventListener('pointerleave', () => { if (hovered === group) clearCard(); });
  }
}

export function timelinePreview(id, host) {
  return preview(id, host, false);
}

export function spriteSettings(panel) {
  const enabled = el('input');
  enabled.type = 'checkbox';
  enabled.className = 'switch';
  enabled.setAttribute('aria-label', '后台自动生成雪碧图预览');
  const quota = el('input');
  quota.type = 'number';
  quota.min = 1;
  quota.max = 2147483647;
  quota.required = true;
  quota.setAttribute('aria-label', '雪碧图磁盘上限（MB）');
  const summary = el('small');
  const clean = btn('清理雪碧图缓存', async () => {
    if (!confirm('清理全部雪碧图缓存？影片和封面会保留。开启自动生成后，空闲时会重新生成。')) return;
    const result = await update('maintenance/clear-sprites', 'POST');
    clearCard();
    notify('已清理 ' + result.removed + ' 张雪碧图');
  });
  const apply = btn('保存上限', () => {
    if (quota.reportValidity()) return update('settings/sprites', 'PUT', { quota_mb: quota.valueAsNumber });
  });
  enabled.onchange = safe(() => update('settings/sprites', 'PUT', { enabled: enabled.checked }));
  panel.classList.add('sprite-settings');
  const label = el('label');
  label.append(enabled);
  panel.append(settingRow('后台自动生成雪碧图预览', '播放影片或生成封面时暂停，空闲后继续。', label),
    settingRow('雪碧图磁盘上限（MB）', '达到上限后暂停生成，保留已有预览。', quota, apply),
    settingRow('雪碧图缓存', summary, clean));

  let busy = false;
  let previous;
  let request = 0;
  function occupancy(result) {
    summary.textContent = '已生成 ' + result.ready + ' 张 · 占用 ' + bytes(result.bytes) + ' · 待处理 ' + result.pending;
  }
  document.addEventListener('status', async () => {
    if (!panel.offsetWidth || busy || !previous) return;
    const ticket = ++request;
    try {
      const result = await api('settings/sprites');
      // Poll only the counters. Leave an unfinished quota edit alone.
      if (request === ticket) occupancy(result);
    } catch { /* The next status poll will retry. */ }
  });
  function display(result) {
    previous = result;
    enabled.checked = result.enabled;
    quota.value = result.quota_mb;
    occupancy(result);
  }
  async function update(path, method, body) {
    if (busy) return;
    request++;
    const controls = [enabled, quota, clean, apply];
    busy = true;
    controls.forEach(n => { n.disabled = true; });
    try {
      const result = await api(path, method, body);
      display(result);
      return result;
    } catch (error) {
      if (previous) display(previous);
      throw error;
    } finally {
      busy = false;
      controls.forEach(n => { n.disabled = false; });
    }
  }
  return safe(() => update('settings/sprites'));
}
