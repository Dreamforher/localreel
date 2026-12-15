import { icon } from './icons.js';

const invoke = window.__TAURI__?.core?.invoke;
export const isDesktop = typeof invoke === 'function';

export async function mpvStatus() {
  if (!isDesktop) return { available: false };
  try {
    return await invoke('desktop_mpv_status') || { available: false };
  } catch {
    return { available: false, hint: '无法检测 mpv，请检查桌面版本与 MPV_PATH。' };
  }
}

export async function mpvPlay(payload) {
  if (!isDesktop) return { available: false };
  return invoke('desktop_mpv_play', payload);
}

export function mountPlayerWindowControls(player) {
  const controls = document.querySelector('#window-controls');
  if (!window.__RASBORA_DESKTOP__ || !controls || controls.hidden) return;
  const bar = player.querySelector('.bar');
  bar.append(controls);
  const syncDrag = () => bar.toggleAttribute('data-tauri-drag-region', !document.fullscreenElement);
  syncDrag();
  document.addEventListener('fullscreenchange', syncDrag);
  bar.addEventListener('mousedown', event => {
    if (event.target !== bar || event.button !== 0 || event.detail !== 2 || document.fullscreenElement) return;
    event.preventDefault();
    event.stopPropagation();
    controls.children[1].click();
  });
  player.addEventListener('close', () => {
    document.removeEventListener('fullscreenchange', syncDrag);
    if (controls.parentElement === bar) {
      document.querySelector(document.querySelector('#center').hidden ? 'header' : '.center-bar').append(controls);
    }
  }, { once: true });
}

export async function pickFolder() {
  if (!isDesktop) return null;
  return invoke('pick_folder');
}

export function closeToTray(enabled) {
  return invoke('close_to_tray', { enabled });
}

export async function getAutostart() {
  return isDesktop && invoke('get_autostart');
}

export async function setAutostart(enabled) {
  return isDesktop && invoke('set_autostart', { enabled });
}

export function onAutostartChanged(update) {
  if (isDesktop) window.__TAURI__.event?.listen('autostart-changed', e => update(e.payload));
}

// Use Tauri drag regions, keeping interactive children outside the drag target.
const shell = window.__RASBORA_DESKTOP__ && window.__TAURI__?.window?.getCurrentWindow();
if (shell) {
  const controls = document.querySelector('#window-controls');
  const [minimize, maximize, close] = controls.children;
  controls.hidden = false;
  for (const area of document.querySelectorAll('header, header .brand, header #actions, .center-bar')) {
    area.setAttribute('data-tauri-drag-region', '');
    // Tauri's built-in second click would require a separate internal permission.
    area.addEventListener('mousedown', e => {
      if (e.target !== area || e.button !== 0 || e.detail !== 2) return;
      e.preventDefault();
      e.stopPropagation();
      maximize.click();
    });
  }
  const center = document.querySelector('#center');
  new MutationObserver(() => {
    document.querySelector(center.hidden ? 'header' : '.center-bar').append(controls);
  }).observe(center, { attributes: true, attributeFilter: ['hidden'] });
  async function syncWindow() {
    const full = await shell.isMaximized();
    maximize.replaceChildren(icon(full ? 'unmaximize' : 'maximize'));
    maximize.setAttribute('aria-label', full ? '还原' : '最大化');
  }
  minimize.onclick = () => shell.minimize();
  maximize.onclick = async () => {
    await shell.toggleMaximize();
    await syncWindow();
  };
  close.onclick = () => shell.close();
  window.addEventListener('resize', syncWindow);
  syncWindow();
}
