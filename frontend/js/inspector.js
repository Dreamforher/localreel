import { specs } from './details.js';
import { $, api, btn, el, emit, safe } from './ui.js';

const panel = $('#inspector');
let current;
let ticket = 0;

function release() {
  ticket++;
  const opener = current?.card;
  current = null;
  panel.hidden = true;
  markCard();
  panel.replaceChildren();
  if (opener?.isConnected) opener.querySelector('.filename').focus({ preventScroll: true });
  return true;
}

function confirmDraft() {
  return !current?.dirty?.() || confirm('标签或备注尚未保存，放弃草稿并继续？');
}

export function confirmVideoDraft(id) {
  return current?.id !== id || confirmDraft();
}

export function releaseVideo(id) {
  return current?.id !== id || release();
}

export function closeInspector() {
  return confirmDraft() && release();
}

function markCard() {
  for (const item of document.querySelectorAll('#cards article')) {
    item.classList.toggle('inspected', Number(item.dataset.id) === current?.id);
  }
}
document.addEventListener('listed', markCard);


document.addEventListener('inspect', safe(async ({ detail: { card, id, editTags } }) => {
  const focusTarget = () => panel.querySelector(editTags ? '.tag-entry input' : 'button').focus();
  if (id === current?.id) {
    ticket++;
    focusTarget();
    return;
  }
  const request = ++ticket;
  const v = await api('videos/' + id);
  if (request !== ticket || !confirmDraft()) return;
  const editor = current = { id, card };
  markCard();
  const bar = el('div', '', 'bar');
  const close = btn('关闭', closeInspector, 'close', 'close');
  bar.append(el('h2', '影片资料'), close);
  panel.replaceChildren(bar, el('strong', v.filename));
  if (v.thumb_status === 'ready') {
    const img = el('img', '', 'preview');
    img.alt = '影片封面';
    img.src = '/api/videos/' + id + '/thumb?v=' + v.cover_version;
    const frame = el('div', '', 'preview-frame');
    frame.append(img);
    panel.append(frame);
  } else {
    panel.append(el('small', '暂无封面'));
  }
  panel.append(btn('立即播放', () => emit('open', id), 'btn-primary', 'play'));
  specs(panel, v);
  emit('details', { d: panel, v, editor, confirmDraft, release });
  panel.hidden = false;
  panel.scrollTop = 0;
  focusTarget();
}));
