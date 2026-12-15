import { icon } from './icons.js';
import { closeInspector } from './inspector.js';
import { $, api, btn, el, safe, time, notify, state } from './ui.js';
import { onlineSnapshot, startQueue } from './store.js';
import { lastSave, openPlayer } from './player.js';
import { pref } from './playback-settings.js';
import { cardPreview } from './sprites.js';

let generation = 0;
let auto = true;

function session(snapshotIds, params = null, playlist = false, timestamp) {
  const ids = startQueue(snapshotIds);
  const random = params !== null;
  const failed = new Set();
  let index = -1;
  let skip;
  const navigation = {
    wide: random,
    get auto() { return random ? auto && !failed.has(ids[index]) : index >= 0 && index + 1 < ids.length; },
    step(dir) {
      if (random && dir === 'shuffle') return openAt(index + 1, 1);
      if (dir !== 'shuffle') return openAt(index + dir, dir);
      const candidates = ids.filter(id => id !== ids[index] && !failed.has(id));
      const choice = candidates[Math.floor(Math.random() * candidates.length)];
      return openAt(ids.indexOf(choice), 1);
    },
    failed() {
      if (playlist) {
        if (failed.has(ids[index])) return false;
        failed.add(ids[index]);
        return index + 1 < ids.length;
      }
      if (!random) return;
      failed.add(ids[index]);
      skip.hidden = false;
    },
    controls(screen, leave) {
      const prev = btn(random ? '上一个随机' : '上一部', () => leave(-1));
      const next = btn(random ? '下一个随机' : '下一部', () => leave(1));
      for (const [button, glyph] of [[prev, 'left'], [next, 'right']]) {
        button.title = button.textContent;
        button.setAttribute('aria-label', button.title);
        button.replaceChildren(icon(glyph));
      }
      prev.disabled = index <= 0;
      next.disabled = !random && (index < 0 || index === ids.length - 1);
      const shuffle = btn('', () => leave('shuffle'), 'symbol', 'shuffle');
      shuffle.title = '随机下一部';
      shuffle.setAttribute('aria-label', shuffle.title);
      shuffle.disabled = index < 0 || !ids.some(id => id !== ids[index] && !failed.has(id));
      screen.append(prev, next, shuffle);
      if (!random) {
        const boundary = index < 0 ? '离线详情' :
          [prev.disabled && '已是第一部', next.disabled && '已是最后一部'].filter(Boolean).join(' · ');
        const position = index < 0 ? boundary : (index + 1) + ' / ' + ids.length;
        const count = el('small', position);
        count.title = boundary;
        screen.append(count);
        return;
      }
      const check = el('input');
      const label = el('label', '播完自动播下一个');
      check.type = 'checkbox';
      navigation.updateAuto = () => {
        const endAction = pref('endAction');
        check.disabled = endAction !== 'next';
        check.checked = !check.disabled && auto;
        label.replaceChildren(check, '播完自动播下一个');
        if (check.disabled) label.append(endAction === 'loop' ? '（单曲循环）' : '（停在结尾）');
        label.title = check.disabled ? '请将播放设置中的「单部播完行为」改为「顺播下一部」' : '';
      };
      navigation.updateAuto();
      check.onchange = () => { auto = check.checked; };
      skip = btn('跳过失效影片', () => leave(1));
      skip.hidden = true;
      screen.append(label, skip);
    },
  };

  async function openAt(pos, dir, direct) {
    const ticket = ++generation;
    await lastSave;
    if (ticket !== generation) return;
    if (random && pos >= ids.length) {
      const snapshot = Array.isArray(params);
      const fresh = snapshot ? { ids: params } : await api('videos/random-queue?' + params);
      if (ticket !== generation) return;
      const next = fresh.ids.filter(id => !failed.has(id));
      if (snapshot) {
        for (let i = next.length - 1; i > 0; i--) {
          const j = Math.floor(Math.random() * (i + 1));
          [next[i], next[j]] = [next[j], next[i]];
        }
      }
      if (next.length > 1 && next[0] === ids[index]) {
        [next[0], next[1]] = [next[1], next[0]];
      }
      if (index > 100) {
        const trim = index - 100;
        ids.splice(0, trim);
        index -= trim;
        pos -= trim;
      }
      ids.push(...next);
    }
    // Search at most one round. Failed streams stay excluded until a new shuffle.
    while (direct || (pos >= 0 && pos < ids.length)) {
      const id = direct || ids[pos];
      if (!failed.has(id)) {
        let v;
        try {
          v = await api('videos/' + id);
        } catch (e) {
          if (direct || ![404, 409].includes(e.status)) throw e;
        }
        if (ticket !== generation) return;
        if (direct || v?.is_available) {
          index = pos;
          openPlayer(v, navigation, timestamp);
          timestamp = undefined;
          return;
        }
        notify('目标已离线或移除，已跳过');
        failed.add(id);
      }
      pos += dir;
    }
    throw Error('没有更多可播放的在线影片');
  }

  return (id, start = 0) => openAt(id ? ids.indexOf(id) : start, 1, id);
}

export function playAppearance(id, timestamp) {
  if (closeInspector()) return session([id], null, false, timestamp)(id);
}

export function playPlaylist(ids, start = 0) {
  if (closeInspector()) return session(ids, null, true)(null, start);
}

export async function playSmart(list, random = false, id = null) {
  if (!closeInspector()) return;
  const ticket = ++generation;
  const seed = state.query.get('seed') || '1';
  const snapshot = await api('smart-playlists/' + list.id + '/snapshot?seed=' + seed);
  if (ticket !== generation) return;
  if (!snapshot.ids.length || (id && !snapshot.ids.includes(id))) throw Error('当前没有匹配的在线影片');
  if (!$('#scrim').hidden) $('.close-nav').click();
  if (random) return session([], snapshot.ids)();
  return session(snapshot.ids, null, true)(null, id ? snapshot.ids.indexOf(id) : 0);
}

function openCard(id) {
  if (state.smart && !state.editingSmart && state.videos.get(id)?.is_available) return playSmart(state.smart, false, id);
  if (closeInspector()) return session(onlineSnapshot())(id);
}
document.addEventListener('preview-video', safe(e => session([e.detail])(e.detail)));
document.addEventListener('open', safe(e => openCard(e.detail)));
export function randomPlay(params) {
  const query = new URLSearchParams(params);
  if (localStorage.getItem('includeExtended') === 'true') query.set('include_extended', 'true');
  if (closeInspector()) return session([], query.toString())();
}
$('#random').onclick = $('#mobile-random').onclick = safe(() => {
  if (state.smart && !state.editingSmart) return playSmart(state.smart, true);
  if (state.view !== 'playlist') return randomPlay(state.query);
  if (closeInspector()) return session([], onlineSnapshot())();
});

document.addEventListener('card', ({ detail: { frame, v } }) => {
  const cover = btn('', () => {
    if (!$('#selection').hidden) return;
    if (cover.classList.contains('masked')) {
      cover.classList.remove('masked');
      cover.setAttribute('aria-label', '播放 ' + v.filename);
      return;
    }
    return openCard(v.id);
  });
  cover.className = 'cover';
  cover.setAttribute('aria-label', '播放 ' + v.filename);
  if ($('#conceal').checked) {
    cover.classList.add('masked');
    cover.setAttribute('aria-label', '显示封面 ' + v.filename);
  }
  if (v.thumb_status === 'ready') {
    const img = el('img');
    img.alt = '';
    img.draggable = false;
    img.loading = 'lazy';
    img.src = '/api/videos/' + v.id + '/thumb?v=' + v.cover_version;
    cover.append(img);
  } else {
    cover.textContent = v.thumb_status === 'failed' ? '暂无封面' : '正在生成封面';
  }
  cover.append(el('small', v.duration_sec > 0 ? time(v.duration_sec) : '--:--', 'badge'));
  if (v.is_available && v.width && v.height) {
    const short = Math.min(v.width, v.height);
    const long = Math.max(v.width, v.height);
    const resolution = short >= 2160 || long >= 3840 ? '4K'
      : short >= 1080 || long >= 1920 ? '1080p'
      : short >= 720 || long >= 1280 ? '720p' : 'SD';
    cover.append(el('small', resolution, 'badge resolution'));
  }
  if (v.rating) {
    const rating = el('small', v.rating + ' 星', 'badge rating');
    rating.prepend(icon('star'));
    cover.append(rating);
  }
  if (!v.is_available) cover.append(el('small', '离线', 'badge unavailable'));
  if (v.last_position_sec > 3 && v.duration_sec) {
    const p = el('progress');
    p.setAttribute('aria-label', '已播放');
    p.max = v.duration_sec;
    p.value = v.last_position_sec;
    cover.append(p);
  }
  const float = el('span', '', 'play-float play-badge');
  float.append(icon('play'));
  cover.append(float);
  frame.prepend(cover);
  cardPreview(cover, v);
});

