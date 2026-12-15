import { mpvPlay, mpvStatus } from './desktop.js';

// External playback has no event stream. Keep the session clock in the web player.
export const nativeMpv = {
  capabilities: Object.freeze({ audioTracks: true, embeddedSubtitles: true, exactFrameStep: true, pip: false }),
  get preferred() { return localStorage.getItem('preferMpv') === 'true'; },
  set preferred(value) { localStorage.setItem('preferMpv', String(value)); },
  async launch(video, start, rate) {
    const status = await mpvStatus();
    if (!status.available) throw Error(status.hint || '请先安装 mpv 并设置 MPV_PATH。');
    const path = video.path || [video.root_path, video.rel_path].join('/');
    await mpvPlay({ path, start_sec: start, rate, title: video.filename });
  },
};

// The UI owns the queue, session
// clock and progress POSTs. An engine exposes playback state and media events.
const factories = new Map([['html-video', createHtmlVideoEngine]]);
let defaultKind = 'html-video';

export function registerPlayerEngine(kind, factory, { useByDefault = false } = {}) {
  if (!kind || typeof factory !== 'function') throw TypeError('无效的播放引擎');
  factories.set(kind, factory);
  if (useByDefault) defaultKind = kind;
}

export function describeSource(video) {
  return { videoId: video.id, url: '/api/videos/' + video.id + '/stream' };
}

// State reads are synchronous snapshots. Commands resolve on acknowledgement,
// including destroy, so the next session can safely reuse the output device.
export function createPlayerEngine(kind = defaultKind, target, options = {}) {
  const factory = factories.get(kind);
  if (!factory) throw Error('未知的播放引擎 ' + kind);
  return factory(target, options);
}

export function createHtmlVideoEngine(video, { session } = {}) {
  const stage = video.parentElement;
  const controller = new AbortController();
  const on = (type, listener) => video.addEventListener(type, () => listener({ type, session }),
    { signal: controller.signal });
  const capabilities = Object.freeze({
    audioTracks: !!video.audioTracks,
    embeddedSubtitles: false,
    exactFrameStep: false,
    pip: !!document.pictureInPictureEnabled && typeof video.requestPictureInPicture === 'function',
  });
  video.controls = false;
  video.playsInline = true;
  video.preload = 'metadata';
  let aspect = 'contain';
  let rotation = 0;
  let mirror = false;
  let track;
  let offset = 0;
  let cues = [];
  let renderCues;

  function getState() {
    const { currentTime, duration, paused, ended, error, playbackRate, muted, volume,
      buffered, videoWidth, videoHeight, seeking } = video;
    return { currentTime, duration: Number.isFinite(duration) ? duration : 0,
      paused, ended, error: error && { code: error.code, message: error.message },
      playbackRate, muted, volume, videoWidth, videoHeight, seeking, capabilities,
      buffered: Array.from({ length: buffered.length }, (_, i) => ({
        start: buffered.start(i), end: buffered.end(i),
      })),
    };
  }
  async function seek(seconds) {
    if (Number.isFinite(seconds) && Number.isFinite(video.duration)) {
      video.currentTime = Math.max(0, Math.min(video.duration, seconds));
    }
  }
  function layout() {
    const swap = rotation % 180;
    let w = swap ? stage.clientHeight : stage.clientWidth;
    let h = swap ? stage.clientWidth : stage.clientHeight;
    const ratio = { '16:9': 16 / 9, '4:3': 4 / 3, '21:9': 21 / 9 }[aspect];
    if (ratio) {
      w = Math.min(w, h * ratio);
      h = w / ratio;
    }
    Object.assign(video.style, {
      objectFit: ratio ? 'fill' : aspect,
      width: w + 'px', height: h + 'px',
      transform: 'scaleX(' + (mirror ? -1 : 1) + ') rotate(' + rotation + 'deg)',
    });
  }
  const resize = new ResizeObserver(layout);
  resize.observe(stage);

  async function setSubtitleOffset(seconds) {
    offset = seconds;
    const now = video.currentTime;
    const active = [];
    for (const [cue, start, end] of cues) {
      cue.startTime = Math.max(0, start + offset);
      cue.endTime = Math.max(cue.startTime, end + offset);
      if (cue.startTime <= now && now < cue.endTime) active.push(cue);
    }
    // The browser can defer updating activeCues until playback resumes.
    renderCues?.(active);
  }
  function clearTrack() {
    if (!track) return;
    track.onload = track.onerror = track.oncuechange = null;
    track.track.mode = 'disabled';
    track.remove();
    cues = [];
    renderCues = null;
    track = null;
  }
  async function setSubtitleTrack(source, show, fail) {
    clearTrack();
    show('');
    if (!source) return;
    track = document.createElement('track');
    track.kind = 'subtitles';
    track.label = source.label;
    track.src = source.url;
    track.onerror = fail;
    // Use the browser's VTT parser, but keep captions upright when rotating
    // or mirroring the image. Only plain text ever reaches the overlay.
    renderCues = active => {
      show(Array.from(active, cue => cue.getCueAsHTML().textContent).join('\n'));
    };
    track.oncuechange = () => renderCues(track.track.activeCues || []);
    track.onload = () => {
      cues = Array.from(track.track.cues || [], cue => [cue, cue.startTime, cue.endTime]);
      setSubtitleOffset(offset);
    };
    video.append(track);
    track.track.mode = 'hidden';
  }

  async function capture() {
    if (video.readyState < 2 || !video.videoWidth) throw Error('当前画面尚未就绪');
    const canvas = document.createElement('canvas');
    const swap = rotation % 180;
    canvas.width = swap ? video.videoHeight : video.videoWidth;
    canvas.height = swap ? video.videoWidth : video.videoHeight;
    const ctx = canvas.getContext('2d');
    if (!ctx) throw Error('当前帧截图失败');
    ctx.translate(canvas.width / 2, canvas.height / 2);
    ctx.scale(mirror ? -1 : 1, 1);
    ctx.rotate(rotation * Math.PI / 180);
    ctx.filter = video.style.filter || 'none';
    ctx.drawImage(video, -video.videoWidth / 2, -video.videoHeight / 2);
    return new Promise((resolve, reject) => canvas.toBlob(blob =>
      blob ? resolve(blob) : reject(Error('当前帧截图失败')), 'image/png'));
  }

  return {
    on, getState, capabilities, seek, capture, setSubtitleTrack, setSubtitleOffset,
    async load(source) { video.src = source.url; },
    play: () => video.play(),
    pause: async () => video.pause(),
    seekBy: delta => seek(video.currentTime + delta),
    async setRate(rate) { video.defaultPlaybackRate = video.playbackRate = rate; },
    async setVolume(volume) { video.volume = Math.max(0, Math.min(1, volume)); },
    async setMuted(muted) { video.muted = muted; },
    async setAspect(mode) { aspect = mode; layout(); },
    async setTransform(degrees, flipped) { rotation = degrees; mirror = flipped; layout(); },
    async setFilter({ brightness, contrast, saturation }) {
      video.style.filter = 'brightness(' + brightness + '%) contrast(' + contrast + '%) saturate(' + saturation + '%)';
    },
    togglePip: async () => document.pictureInPictureElement ? document.exitPictureInPicture() : video.requestPictureInPicture(),
    async destroy() {
      controller.abort();
      resize.disconnect();
      clearTrack();
      video.pause();
      video.removeAttribute('src');
      video.load();
    },
  };
}
