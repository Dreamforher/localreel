import { isDesktop, mountPlayerWindowControls } from './desktop.js';
import { nativeMpv, createPlayerEngine, describeSource } from './player-engine.js';
import { playerControls } from './player-controls.js';
import { pref } from './playback-settings.js';
import { specs } from './details.js';
import { icon } from './icons.js';
import { autoResume } from './preferences.js';
import { $, api, btn, change, dialog, el, emit, notify, safe, time } from './ui.js';

export let lastSave = Promise.resolve();
// Remain active across the gap between two queue entries, including the final POST.
export let playbackActive = false;

function finishPlayback() {
  playbackActive = false;
  // Resume positions alone do not bump either library revision.
  change();
}

export function openPlayer(v, navigation, timestamp) {
  const id = v.id;
  const resumeEnabled = autoResume();
  const editor = {};
  const d = dialog(v.filename, event => controls.exit(event), { modal: false });
  playbackActive = true;
  const screen = el('section', '', 'screen');
  const movie = el('video');
  const hint = el('p');
  const panel = el('section', '', 'player-info');
  panel.id = 'player-info';
  panel.setAttribute('aria-label', '影片资料');
  d.className = 'player';
  const wide = btn('', () => setWide(!navigation.wide, true), 'wide-toggle');
  wide.setAttribute('aria-controls', panel.id);
  d.querySelector('.close').before(wide);
  mountPlayerWindowControls(d);
  let motion;
  setWide(navigation.wide);
  function setWide(collapse, animate = false) {
    navigation.wide = collapse;
    wide.setAttribute('aria-expanded', String(!collapse));
    wide.replaceChildren(icon(collapse ? 'panel' : 'screen'), collapse ? '展开资料栏' : '影院宽屏');
    if (motion) {
      motion.onfinish = null;
      motion.cancel();
    }
    panel.inert = collapse;
    if (!animate || matchMedia('(prefers-reduced-motion: reduce)').matches) {
      panel.hidden = collapse;
      return;
    }
    panel.hidden = false;
    motion = panel.animate([
      { opacity: 1, transform: 'translateX(0)' },
      { opacity: 0, transform: 'translateX(12px)' },
    ], { duration: 160, easing: 'ease-out', direction: collapse ? 'normal' : 'reverse' });
    motion.onfinish = () => { panel.hidden = collapse; };
  }
  const stage = el('div', '', 'video-stage');
  const resume = btn('', play, 'play-badge', 'play');
  resume.setAttribute('aria-label', '点击播放继续');
  resume.title = '点击播放继续';
  resume.hidden = true;
  stage.append(movie, resume);
  screen.append(stage, hint);
  d.append(screen, panel);
  const session = Array.from(crypto.getRandomValues(new Uint32Array(4)), n =>
    n.toString(16).padStart(8, '0')
  ).join('');
  const engine = createPlayerEngine(undefined, movie, { session });
  const state = engine.getState;
  let since = null;
  let elapsed = 0;
  let seq = 0;
  let hasPlayed = false;
  let started = null;
  let registered = false;
  let closed = false;
  const endpoint = 'videos/' + id + '/progress';
  let hudTimer;
  let keyboardFocus = false;
  let playbackFailed = false;
  function keepHud() {
    const { paused, error } = state();
    return paused || error || playbackFailed || !resume.hidden || keyboardFocus ||
      d.querySelector('.player-menu:not([hidden]), input[type=range]:active');
  }
  function wakeHud() {
    clearTimeout(hudTimer);
    if (closed) return;
    d.classList.remove('hud-hidden');
    if (keepHud()) return;
    hudTimer = setTimeout(() => {
      if (!keepHud()) d.classList.add('hud-hidden');
    }, 2500);
  }
  d.addEventListener('focusin', event => {
    keyboardFocus = event.target.matches(':focus-visible') &&
      !!event.target.closest('.bar, .player-tools');
  });
  for (const event of ['pointermove', 'pointerdown', 'focusout']) {
    d.addEventListener(event, () => {
      keyboardFocus = false;
      wakeHud();
    });
  }
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture', 'keydown', 'focusin', 'input', 'change']) {
    d.addEventListener(event, wakeHud);
  }
  $('#toast').addEventListener('beforetoggle', wakeHud);

  function stopClock() {
    if (since !== null) {
      elapsed += (performance.now() - since) / 1000;
      since = null;
    }
  }

  function register(keepalive = false) {
    // Share one in-flight start across pause, heartbeat and close saves.
    started ??= api(endpoint, 'POST', { session, seq: 0, started: true, play_generation: v.play_generation }, { keepalive })
      .then(() => { registered = true; }, error => {
        started = null;
        notify(error.message);
      });
    return started;
  }

  async function save(ended = false, keepalive = false) {
    if (!hasPlayed || closed) return;
    const { currentTime, duration } = state();
    const body = {
      session,
      seq: ++seq,
      // Start-over sessions still count watch time but never rewrite a bookmark.
      ended,
      preserve_position: !resumeEnabled,
      position: currentTime || 0,
      duration,
      played: elapsed + (since === null ? 0 : (performance.now() - since) / 1000),
    };
    if (!registered) {
      await register(keepalive);
      if (!registered) return;
    }
    const result = await api(endpoint, 'POST', body, { keepalive });
    if (result.counted) {
      v.play_count++;
      v.last_played_at = new Date().toISOString();
      updateStats();
    }
  }

  const hide = safe(() => save(state().ended, true));
  const visibility = () => {
    if (document.hidden) hide();
  };
  window.addEventListener('pagehide', hide);
  document.addEventListener('visibilitychange', visibility);
  const timer = setInterval(
    safe(() => {
      if (!state().paused) return save();
    }),
    5000
  );

  function confirmDraft() {
    return !closed && (!editor.dirty() || confirm('标签或备注尚未保存，放弃草稿并继续？'));
  }

  async function leave(dir) {
    if (!confirmDraft()) return;
    if (!dir) return release();
    // Cover even a suspended modal while close restores focus and the queue
    // waits for progress, engine teardown and the next detail request.
    const curtain = el('div', '', 'player-transition');
    curtain.popover = 'manual';
    document.body.append(curtain);
    curtain.showPopover();
    try {
      const removed = new Promise(resolve => d.addEventListener('close', resolve, { once: true }));
      release(true);
      await removed;
      await navigation.step(dir);
    } catch (error) {
      // A queue with no remaining playable entries also exits playback.
      if (!document.querySelector('dialog.player[open]')) finishPlayback();
      throw error;
    } finally {
      curtain.remove();
    }
  }

  function release(continuing = false) {
    if (closed) return Promise.resolve(false);
    stopClock();
    lastSave = save(state().ended, true)
      .catch(e => notify('未能保存播放进度：' + e.message));
    closed = true;
    clearTimeout(hudTimer);
    $('#toast').removeEventListener('beforetoggle', wakeHud);
    clearInterval(timer);
    window.removeEventListener('pagehide', hide);
    document.removeEventListener('visibilitychange', visibility);
    controls.destroy(continuing);
    lastSave = Promise.all([lastSave, engine.destroy().catch(e => notify('未能关闭播放引擎：' + e.message))]);
    if (!continuing) lastSave = lastSave.finally(finishPlayback);
    d.close();
    // A closed dialog has no accessible name but still exposes the old heading until 'close'.
    if (continuing) d.remove();
    return lastSave.then(() => true);
  }

  async function play() {
    try {
      await engine.play();
    } catch (error) {
      if (closed || error.name === 'AbortError') return;
      if (error.name === 'NotAllowedError') {
        resume.hidden = false;
      } else {
        failed();
      }
    }
  }

  engine.on('playing', () => {
    resume.hidden = true;
    if (closed) return;
    playbackFailed = false;
    wakeHud();
    if (since === null) since = performance.now();
    hasPlayed = true;
    if (!registered) register();
  });
  engine.on('seeking', stopClock);
  engine.on('waiting', stopClock);
  engine.on('pause', safe(() => {
    wakeHud();
    stopClock();
    if (!state().ended) return save();
  }));
  engine.on('ended', safe(() => {
    if (closed) return;
    stopClock();
    if (controls.restartLoop()) return play();
    const action = pref('endAction');
    if (action === 'loop') {
      engine.seek(0);
      return play();
    }
    if (action === 'next' && navigation.auto && !d.nextElementSibling?.matches('dialog[open]')) return leave(1);
    return save(true);
  }));
  engine.on('loadedmetadata', () => {
    if (closed) return;
    if (timestamp != null) engine.seek(timestamp);
    else if (resumeEnabled && v.last_position_sec > 3 && v.last_position_sec < state().duration) {
      engine.seek(v.last_position_sec);
      hint.textContent = '已从 ' + time(v.last_position_sec) + ' 继续播放';
    }
    if (!state().videoWidth) return failed();
    setFrame.disabled = !(v.duration_sec > 0);
    play();
  });
  function failed() {
    if (closed) return;
    playbackFailed = true;
    clearTimeout(hudTimer);
    d.classList.remove('hud-hidden');
    resume.hidden = true;
    setFrame.disabled = true;
    hint.textContent = '当前浏览器无法播放，请检查磁盘与编码支持。视频 ' +
      (v.video_codec || '未知') + '，音频 ' + (v.audio_codec || '未知') +
      '。文件 ' + v.root_path + '/' + v.rel_path;
    if (playNative) hint.prepend(btn('用原生 mpv 播放', playNative));
    if (navigation.failed() && pref('endAction') === 'next' && !d.nextElementSibling?.matches('dialog[open]')) {
      notify('此影片无法播放，已跳过');
      safe(leave)(1);
    }
  }
  engine.on('error', failed);

  const result = el('p', v.cover_error || '');
  result.setAttribute('role', 'status');
  let requestNumber = 0;
  async function cover(body) {
    const ticket = ++requestNumber;
    const url = 'videos/' + id;
    const job = await api(url + '/cover', 'POST', body);
    if (closed || ticket !== requestNumber) return;
    result.textContent = '正在截取封面…';
    while (!closed && ticket === requestNumber) {
      await new Promise(resolve => setTimeout(resolve, 500));
      if (closed || ticket !== requestNumber) return;
      const item = await api(url);
      if (closed || ticket !== requestNumber) return;
      if (item.cover_req_version !== job.cover_req_version) {
        result.textContent = '已由更新的封面请求接管';
        return;
      }
      if (item.cover_pending) continue;
      wakeHud();
      result.textContent = item.cover_error || (item.cover_version === v.cover_version ?
        '源文件已变更，请重新打开影片' : '封面已更新');
      v.cover_version = item.cover_version;
      change();
      return;
    }
  }
  const setFrame = btn('将当前画面设为封面', () => cover({ position_sec: state().currentTime }));
  setFrame.disabled = true;
  const reset = btn('恢复默认封面', () => cover({ reset: true }));
  reset.disabled = !v.is_available;
  const toolbar = el('div', '', 'player-tools');
  const queue = el('div', '', 'queue-tools');
  navigation.controls(queue, leave);
  const covers = el('div', '', 'cover-tools');
  setFrame.prepend(icon('photo'));
  reset.prepend(icon('refresh'));
  covers.append(setFrame, reset);
  screen.append(toolbar, result);
  const initialTime = timestamp ?? (resumeEnabled && v.last_position_sec > 3 ? v.last_position_sec : 0);
  const playNative = isDesktop && v.is_available && (async () => {
    await engine.pause();
    const { currentTime, playbackRate, error } = state();
    try {
      await nativeMpv.launch(v, currentTime || (error ? initialTime : 0), playbackRate);
    } catch (e) {
      notify(e.message || String(e));
    }
  });
  const controls = playerControls({ d, stage, toolbar, engine, video: v, play, playNative, queue, covers,
    wakeHud, navigation, leave });

  async function start() {
    if (playNative && nativeMpv.preferred) {
      try {
        await nativeMpv.launch(v, initialTime, state().playbackRate);
        if (!closed && !editor.dirty()) return release();
      } catch (e) {
        notify(e.message || String(e));
      }
    }
    if (!closed) engine.load(describeSource(v)).catch(failed);
  }
  if (v.is_available) start();
  else hint.textContent = '根目录离线，接回原盘后重新扫描';

  const updateStats = specs(panel, v);
  emit('details', { d: panel, v, editor, confirmDraft, release });
  const score = panel.querySelector('.score');
  score.before(controls.markerPanel);
  score.prepend(el('h3', '收藏与评分'));
  score.append(panel.querySelector('.add-playlist'));
  panel.querySelector('.annotations').prepend(el('h3', '标签与备注'));
  const files = panel.querySelector('.file-actions');
  files.prepend(el('h3', '文件操作'));
  if (playNative) files.querySelector('.btn-danger').before(btn('原生 mpv', playNative, '', 'play'));
}
