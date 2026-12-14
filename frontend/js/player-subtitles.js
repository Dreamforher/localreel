import { api, btn, el, safe } from './ui.js';
import { pref, sizes, positions } from './playback-settings.js';

function decodeSubtitle(bytes) {
  const [a, b] = new Uint8Array(bytes);
  if (a === 0xff && b === 0xfe) return new TextDecoder('utf-16le').decode(bytes);
  if (a === 0xfe && b === 0xff) return new TextDecoder('utf-16be').decode(bytes);
  for (const encoding of ['utf-8', 'gb18030', 'big5', 'windows-1252']) {
    try {
      return new TextDecoder(encoding, { fatal: true }).decode(bytes);
    } catch { /* Try the next local encoding. */ }
  }
}

function localVtt(bytes) {
  let text = decodeSubtitle(bytes);
  if (!text) throw Error('无法读取字幕内容');
  text = text.replace(/\r\n?/g, '\n').trimStart();
  if (/^WEBVTT\b/.test(text)) return text;
  const stamp = (hours, rest, millis) => hours.padStart(2, '0') + rest + '.' + millis.padEnd(3, '0');
  return 'WEBVTT\n\n' + text.replace(
    /^[ \t]*(\d+)(:\d\d:\d\d)[,.](\d{1,3})[ \t]*-->[ \t]*(\d+)(:\d\d:\d\d)[,.](\d{1,3})(?=[ \t]|$)/gm,
    (_, h1, t1, ms1, h2, t2, ms2) => stamp(h1, t1, ms1) + ' --> ' + stamp(h2, t2, ms2));
}

export function setupSubtitles(engine, video, stage, menu, osd, choices, signal) {
  const caption = el('div', '', 'captions');
  caption.dataset.size = pref('subtitleSize');
  caption.dataset.position = pref('subtitlePosition');
  stage.append(caption);
  let current;
  let previous;
  let local;
  const key = 'subtitle:' + video.id + ':' + video.size_bytes + ':' + video.mtime;
  let saved;
  try {
    saved = JSON.parse(localStorage.getItem(key));
  } catch { /* Ignore unavailable storage or malformed preferences. */ }
  let offset = 0;
  function remember() {
    // A picker Blob URL expires on close and cannot be loaded next time.
    if (current === local && local) return;
    try {
      localStorage.setItem(key, JSON.stringify({ name: current?.name ?? null, offset }));
    } catch { /* Playback also works without persistent storage. */ }
  }
  let manual = false;
  let tracks = [];
  const trackList = el('div', '', 'track-list');
  const file = el('input');
  file.type = 'file';
  file.accept = '.srt,.vtt';
  file.hidden = true;
  file.setAttribute('aria-label', '选择本地字幕文件');
  file.onchange = safe(async () => {
    const source = file.files[0];
    file.value = '';
    if (!source) return;
    if (source.size > 5 * 1024 ** 2 || !/\.(srt|vtt)$/i.test(source.name)) {
      throw Error('请选择 5 MB 以内的 SRT 或 VTT 字幕');
    }
    manual = true;
    const text = localVtt(await source.arrayBuffer());
    if (signal.aborted) return;
    if (local) URL.revokeObjectURL(local.url);
    local = { label: source.name, name: source.name, url: URL.createObjectURL(new Blob([text], { type: 'text/vtt' })) };
    select(local);
  });
  signal.addEventListener('abort', () => { if (local) URL.revokeObjectURL(local.url); });

  function draw() {
    trackList.replaceChildren();
    for (const item of [null, ...tracks, ...(local ? [local] : [])]) {
      const action = btn(item ? item.name : '关闭字幕', () => {
        manual = true;
        select(item);
      });
      action.setAttribute('aria-pressed', item === (current || null));
      trackList.append(action);
    }
  }
  function select(item) {
    current = item;
    if (item) previous = item;
    if (manual) remember();
    engine.setSubtitleTrack(item, text => { caption.textContent = text; }, () => osd('字幕加载失败'));
    draw();
  }
  function toggle() {
    manual = true;
    const next = current ? null : previous || tracks[0];
    select(next);
    osd(next ? '字幕 · ' + next.label : tracks.length || local ? '已关闭字幕' : '暂无字幕');
  }
  draw();
  if (video.is_available) {
    api('videos/' + video.id + '/subtitles', 'GET', undefined, { signal }).then(list => {
      if (signal.aborted) return;
      tracks = list;
      const match = list.find(track => track.name === saved?.name);
      if (!manual && (match || saved?.name === null)) {
        if (Number.isFinite(saved.offset)) setOffset(saved.offset);
        select(match || null);
      } else if (!manual && pref('autoSubtitle') && list.length) select(list[0]);
      else draw();
    }).catch(() => { if (!signal.aborted) osd('同目录字幕不可用'); });
  }
  const output = el('span', '0.0s');
  function setOffset(seconds) {
    offset = seconds;
    engine.setSubtitleOffset(offset);
    output.textContent = (offset > 0 ? '+' : '') + offset.toFixed(1) + 's';
  }
  function shift(delta) {
    setOffset(delta ? offset + delta : 0);
    remember();
    osd('字幕偏移 ' + output.textContent);
  }
  const adjust = el('div', '', 'player-row');
  adjust.append(btn('−0.5s', () => shift(-0.5)), output, btn('+0.5s', () => shift(0.5)), btn('归零', () => shift(0)));
  menu.append(trackList, file, btn('选择本地字幕', () => file.click(), '', 'folder'),
    el('small', '字号'), choices(sizes, caption.dataset.size, value => { caption.dataset.size = value; }),
    el('small', '底部位置'), choices(positions, caption.dataset.position, value => { caption.dataset.position = value; }),
    el('small', '字幕时间偏移'), adjust);
  return toggle;
}
