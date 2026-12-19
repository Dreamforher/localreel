import { icon } from './icons.js';
import { pref, rates } from './playback-settings.js';
import { setupSubtitles } from './player-subtitles.js';
import { timeline } from './player-timeline.js';
import { btn, downloadMovie, el, safe, time } from './ui.js';

function symbol(name, glyph, action) {
  const button = btn('', action, 'symbol', glyph);
  button.title = name;
  button.setAttribute('aria-label', name);
  return button;
}

function choices(items, initial, apply) {
  const row = el('div', '', 'player-row');
  for (const [value, text] of Object.entries(items)) {
    const button = btn(text, () => {
      apply(value);
      row.select(value);
    });
    button.dataset.value = value;
    row.append(button);
  }
  row.select = value => {
    for (const b of row.children) b.setAttribute('aria-pressed', String(value) === b.dataset.value);
  };
  row.select(initial);
  return row;
}

function slider(name, min, max, change) {
  const field = el('input');
  field.type = 'range';
  field.setAttribute('aria-label', name);
  field.min = min;
  field.max = max;
  field.oninput = () => change(Number(field.value));
  return field;
}

function picture(engine, menu, osd) {
  let degrees = 0;
  let mirror = false;
  const rotation = choices({ 0: '0°', 90: '90°', 180: '180°', 270: '270°' }, 0, rotate);
  function rotate(value = (degrees + 90) % 360) {
    degrees = Number(value);
    engine.setTransform(degrees, mirror);
    rotation.select(value);
    osd('旋转 ' + degrees + '°');
  }
  const flip = btn('水平镜像', () => {
    mirror = !mirror;
    flip.setAttribute('aria-pressed', mirror);
    engine.setTransform(degrees, mirror);
  });
  flip.setAttribute('aria-pressed', 'false');
  menu.append(el('small', '画面比例'), choices({
    contain: '原始适配', cover: '铺满去黑边', fill: '拉伸', '16:9': '16:9', '4:3': '4:3', '21:9': '21:9',
  }, 'contain', engine.setAspect), el('small', '旋转'), rotation, flip);
  const filters = {};
  const fields = [];
  for (const [key, name] of Object.entries({ brightness: '亮度', contrast: '对比度', saturation: '饱和度' })) {
    const label = el('label', name);
    const amount = el('span', '100%');
    const input = slider(name, 0, 200, value => {
      filters[key] = value;
      amount.textContent = value + '%';
      engine.setFilter(filters);
    });
    input.value = filters[key] = 100;
    fields.push(input);
    label.append(input, amount);
    menu.append(label);
  }
  menu.append(btn('复位滤镜', () => {
    for (const field of fields) {
      field.value = 100;
      field.oninput();
    }
  }));
  return rotate;
}

export function playerControls({ d, stage, toolbar, engine, video, play, playNative, queue, covers, wakeHud, navigation, leave }) {
  const controller = new AbortController();
  const { signal } = controller;
  const state = engine.getState;
  const notice = el('div', '', 'player-osd');
  notice.setAttribute('aria-live', 'polite');
  stage.append(notice);
  let timeout;
  function osd(message) {
    notice.textContent = message;
    clearTimeout(timeout);
    timeout = setTimeout(() => { notice.textContent = ''; }, 1200);
  }

  const progress = timeline(engine, video.id, osd, play);
  const left = el('div', '', 'transport');
  const right = el('div', '', 'playback-actions');
  toolbar.append(progress.rail, left, progress.clock, right);
  function togglePlay() {
    if (state().paused) return play();
    engine.pause();
  }
  function skip(direction, large = false) {
    const delta = direction * pref(large ? 'largeStep' : 'seekStep');
    engine.seekBy(delta);
    osd((delta > 0 ? '快进 ' : '快退 ') + Math.abs(delta) + ' 秒 · ' + time(state().currentTime));
  }
  const toggle = symbol('播放', 'play', togglePlay);
  toggle.classList.add('play-toggle');
  const updatePlay = () => {
    toggle.title = state().paused ? '播放' : '暂停';
    toggle.setAttribute('aria-label', toggle.title);
    toggle.replaceChildren(icon(state().paused ? 'play' : 'pause'));
  };
  engine.on('play', updatePlay);
  engine.on('pause', updatePlay);
  const step = pref('seekStep') + 's';
  left.append(toggle, btn('−' + step, () => skip(-1)), btn('+' + step, () => skip(1)), queue);

  let panel;
  function dismiss() {
    if (!panel) return;
    panel.trigger.setAttribute('aria-expanded', 'false');
    if (panel.box.contains(document.activeElement)) {
      const focus = panel.trigger.offsetWidth ? panel.trigger : tools.trigger;
      focus.focus({ preventScroll: true });
    }
    panel.box.hidden = true;
    panel = null;
    wakeHud();
  }
  function menu(name, glyph) {
    const box = el('section', '', 'player-menu');
    box.setAttribute('aria-label', name);
    box.hidden = true;
    d.append(box);
    function show() {
      const same = panel?.box === box;
      dismiss();
      if (same) return;
      panel = { box, trigger };
      trigger.setAttribute('aria-expanded', 'true');
      box.hidden = false;
      const rect = (trigger.offsetWidth ? trigger : tools.trigger).getBoundingClientRect();
      box.style.left = Math.max(8, Math.min(rect.right - box.offsetWidth, innerWidth - box.offsetWidth - 16)) + 'px';
      const above = rect.top - 8;
      const below = innerHeight - rect.bottom - 8;
      const up = above > below;
      box.style.maxHeight = Math.max(96, (up ? above : below) - 8) + 'px';
      box.style.top = Math.max(8, up ? above - box.offsetHeight : rect.bottom + 8) + 'px';
      box.scrollTop = 0;
      wakeHud();
    }
    const trigger = symbol(name, glyph, show);
    trigger.setAttribute('aria-expanded', 'false');
    right.append(trigger);
    return { box, trigger, show };
  }
  window.addEventListener('resize', dismiss, { signal });
  d.addEventListener('scroll', event => {
    if (event.target === d) dismiss();
  }, { signal });
  d.addEventListener('pointerdown', event => {
    // The close button must consume only one layer, even on a pointer click.
    if (panel && !event.target.closest('.close') &&
        !panel.box.contains(event.target) && !panel.trigger.contains(event.target)) dismiss();
  });
  const volume = slider('音量', 0, 100, value => adjustVolume(value));
  const mute = symbol('静音', 'volume', () => {
    engine.setMuted(!state().muted);
    osd(state().muted ? '静音' : '取消静音');
  });
  function adjustVolume(value) {
    engine.setMuted(false);
    engine.setVolume(value / 100);
    osd('音量 ' + Math.round(100 * state().volume) + '%');
  }
  function adjustBy(direction) {
    adjustVolume(Math.round(state().volume * 100) + direction * pref('volumeStep'));
  }
  function updateVolume() {
    const { volume: level, muted } = state();
    volume.value = Math.round(level * 100);
    mute.title = muted ? '取消静音' : '静音';
    mute.setAttribute('aria-label', mute.title);
    mute.replaceChildren(icon(muted || !level ? 'mute' : 'volume'));
    localStorage.setItem('volume', level);
    localStorage.setItem('muted', muted);
  }
  const savedVolume = Number(localStorage.getItem('volume') ?? 1);
  engine.setVolume(Number.isFinite(savedVolume) ? savedVolume : 1);
  engine.setMuted(localStorage.getItem('muted') === 'true');
  updateVolume();
  engine.on('volumechange', updateVolume);
  right.append(mute, volume);

  const speed = menu('播放倍速', 'clock');
  const presets = el('div', '', 'player-row');
  const rateActions = el('div', '', 'player-row');
  const remembered = pref('rememberRate') && Number(localStorage.getItem('lastRate'));
  function rate(value, transient = false) {
    const next = Math.max(0.25, Math.min(4, Number(value.toFixed(2))));
    engine.setRate(next);
    speed.trigger.textContent = next + 'x';
    for (const preset of presets.children) preset.setAttribute('aria-pressed', preset.textContent === next + 'x');
    if (!transient) {
      localStorage.setItem('lastRate', next);
      osd('倍速 ' + next + 'x');
    }
  }
  function changeRate(delta) { rate(state().playbackRate + delta); }
  presets.append(...rates.map(value => btn(value + 'x', () => rate(value))));
  rateActions.append(btn('−0.1x', () => changeRate(-0.1)), btn('复位 1.0x', () => rate(1)),
    btn('+0.1x', () => changeRate(0.1)));
  speed.box.append(el('small', '播放倍速'), presets, rateActions);
  rate(remembered || pref('defaultRate'), true);
  const subtitles = menu('字幕', 'subtitles');
  const toggleSubtitle = setupSubtitles(engine, video, stage, subtitles.box, osd, choices, signal);
  const adjustment = menu('画面调节', 'adjust');
  const rotate = picture(engine, adjustment.box, osd);
  const tools = menu('播放工具', 'more');
  tools.trigger.title = '更多播放工具';
  const help = menu('快捷键速查', 'info');
  const extras = el('div', '', 'player-row');
  tools.box.append(extras);
  if (playNative) tools.box.append(btn('用原生 mpv 播放', () => { dismiss(); return playNative(); }, '', 'play'));
  tools.box.append(btn('下载影片', () => downloadMovie(video.id), '', 'download'));
  tools.box.append(progress.tools, btn('当前帧截图 PNG', async () => {
    const image = await engine.capture();
    const link = el('a');
    link.download = video.filename + '-' + state().currentTime.toFixed(2) + '.png';
    link.href = URL.createObjectURL(image);
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 15000);
  }, '', 'photo'), covers);
  help.box.append(el('strong', '快捷键速查'), el('p', [
    'Space / K　播放、暂停', '← / →　快退、快进（Shift 大步）', '播放时长按 →　临时 2x', '↑ / ↓　音量　 M　静音',
    '0–9　跳到 0%–90%', ', / .　暂停时逐帧后退、前进', '< / > 或 X / C　减速、加速',
    'Z　复位倍速　 V　字幕', '[ / ]　设置 A、B 点　 \\　开关循环', 'P　添加书签　 R　旋转', 'F　全屏　 ?　快捷键速查',
  ].join('\n')));
  const pip = symbol('画中画', 'pip', engine.togglePip);
  pip.disabled = !engine.capabilities.pip;
  extras.append(adjustment.trigger, pip, help.trigger);
  const loop = btn('单曲循环', () => {
    const enabled = pref('endAction') !== 'loop';
    localStorage.setItem('endAction', enabled ? 'loop' : 'next');
    loop.setAttribute('aria-pressed', enabled);
    navigation.updateAuto?.();
    osd(enabled ? '已开启单曲循环' : '顺播下一部');
  });
  loop.setAttribute('aria-pressed', pref('endAction') === 'loop');
  extras.append(loop);
  const close = d.querySelector('.close');
  const web = symbol('网页全屏', 'screen', () => {
    navigation.webFull = !navigation.webFull;
    syncFull();
  });
  const full = symbol('全屏', 'fullscreen', fullscreen);
  right.append(web, full);
  let leavingFull = false;
  let lastNativeExit = -Infinity;
  // A browser-owned Escape can deliver fullscreenchange and dialog cancel
  // in either order. A new keydown is always an independent user action.
  function syncFull() {
    const native = document.fullscreenElement === document.documentElement;
    if (!native && d.classList.contains('true-full')) lastNativeExit = performance.now();
    if (native) navigation.webFull = false;
    const immersive = native || navigation.webFull;
    d.classList.toggle('true-full', native);
    d.classList.toggle('web-full', !!navigation.webFull);
    web.setAttribute('aria-pressed', !!navigation.webFull);
    web.hidden = native;
    full.setAttribute('aria-pressed', native);
    const title = immersive ? '退出全屏' : '关闭';
    close.setAttribute('aria-label', title);
    close.replaceChildren(icon(immersive ? 'fullscreen' : 'close'), title);
    d.scrollTop = 0;
    dismiss();
    wakeHud();
  }
  async function exitFull() {
    if (leavingFull) return;
    navigation.webFull = false;
    leavingFull = true;
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
    } finally {
      leavingFull = false;
      syncFull();
    }
  }
  function exit(event) {
    if (event.type === 'cancel' && event.detail?.type !== 'keydown' && performance.now() - lastNativeExit < 250) return;
    if (panel) return dismiss();
    if (d.matches('.web-full, .true-full') || document.fullscreenElement) return exitFull();
    return leave();
  }
  async function fullscreen() {
    if (document.fullscreenElement || navigation.webFull) return exitFull();
    if (document.fullscreenEnabled) {
      try {
        // Fullscreen belongs to the document so replacing a queue item is safe.
        await document.documentElement.requestFullscreen();
        return;
      } catch { /* Permission or platform restrictions: use the same HUD in-page. */ }
    }
    if (!signal.aborted) {
      navigation.webFull = true;
      syncFull();
    }
  }
  document.addEventListener('fullscreenchange', syncFull, { signal });
  syncFull();
  // Caption clearance follows the actual wrapped toolbar, including random queues.
  const resize = new ResizeObserver(([entry]) => {
    stage.style.setProperty('--hud-height', toolbar.offsetHeight + 'px');
    const narrow = entry.contentRect.width < 340;
    if (narrow === (web.parentNode === extras)) return;
    dismiss();
    if (narrow) extras.append(web);
    else full.before(web);
  });
  resize.observe(toolbar);

  let hold;
  let original;
  function releaseRight(jump) {
    clearTimeout(hold);
    if (original !== undefined) {
      rate(original, true);
      osd('恢复 ' + original + 'x');
      original = undefined;
    } else if (hold && jump) skip(1);
    hold = null;
  }
  const shortcuts = {
    ' ': togglePlay, k: togglePlay,
    arrowleft: event => skip(-1, event.shiftKey),
    arrowup: () => adjustBy(1), arrowdown: () => adjustBy(-1), m: () => mute.click(),
    ',': () => { if (state().paused) engine.seekBy(-1 / 30); },
    '.': () => { if (state().paused) engine.seekBy(1 / 30); },
    '<': () => changeRate(-0.1), '>': () => changeRate(0.1),
    x: () => changeRate(-0.1), c: () => changeRate(0.1), z: () => rate(1),
    v: toggleSubtitle, '[': () => progress.setLoop('a'), ']': () => progress.setLoop('b'),
    '\\': () => progress.setLoop('toggle'), p: progress.bookmark, r: () => rotate(),
    f: fullscreen, '?': help.show,
  };
  d.addEventListener('keydown', safe(event => {
    if (event.defaultPrevented || event.altKey || event.metaKey || event.ctrlKey || event.isComposing) return;
    const key = event.key.toLowerCase();
    if (event.target.closest('input,textarea,select,[contenteditable],[role=combobox]')) return;
    if (key === ' ' && event.target.closest('button,.player-info,.player-menu')) return;
    if (key === 'arrowright') {
      event.preventDefault();
      if (state().paused) {
        if (!event.repeat) skip(1, event.shiftKey);
        return;
      }
      if (event.shiftKey) return skip(1, true);
      if (!event.repeat && !hold) hold = setTimeout(() => {
        if (state().paused) return;
        original = state().playbackRate;
        rate(2, true);
        osd('临时 2x');
      }, 350);
    } else if (/^[0-9]$/.test(key)) {
      event.preventDefault();
      engine.seek(Number(key) * state().duration / 10);
      osd(Number(key) * 10 + '% · ' + time(state().currentTime));
    } else if (Object.hasOwn(shortcuts, key)) {
      event.preventDefault();
      return shortcuts[key](event);
    }
  }));
  window.addEventListener('keyup', event => {
    if (event.key === 'ArrowRight') releaseRight(true);
  }, { signal });
  window.addEventListener('blur', () => releaseRight(false), { signal });

  stage.addEventListener('wheel', event => {
    const mode = pref('wheel');
    if (!event.deltaY || mode === 'off' || event.ctrlKey) return;
    event.preventDefault();
    wakeHud();
    const direction = -Math.sign(event.deltaY);
    if (mode === 'volume') adjustBy(direction);
    if (mode === 'seek') skip(direction);
    if (mode === 'rate') changeRate(direction * 0.1);
  }, { passive: false });
  let single;
  let lastTap = 0;
  let side;
  let lastPointerType;
  stage.style.touchAction = 'manipulation';
  stage.addEventListener('pointerdown', event => { lastPointerType = event.pointerType; });
  stage.addEventListener('click', event => {
    if (event.target.closest('button')) return;
    if ((event.pointerType || lastPointerType) === 'touch') {
      const bounds = stage.getBoundingClientRect();
      const half = event.clientX < bounds.left + bounds.width / 2 ? -1 : 1;
      if (side === half && event.timeStamp - lastTap < 350) {
        skip(half);
        side = null;
      } else {
        side = half;
        lastTap = event.timeStamp;
      }
      return;
    }
    clearTimeout(single);
    if (event.detail === 2 && pref('doubleFull')) safe(fullscreen)();
    else if (pref('clickPlay')) single = setTimeout(togglePlay, pref('doubleFull') ? 270 : 0);
  });

  return {
    exit,
    restartLoop: progress.restartLoop,
    markerPanel: progress.markerPanel,
    destroy(continuing) {
      clearTimeout(single);
      clearTimeout(timeout);
      clearTimeout(hold);
      controller.abort();
      resize.disconnect();
      if (!continuing && document.fullscreenElement) document.exitFullscreen().catch(() => {});
    },
  };
}
