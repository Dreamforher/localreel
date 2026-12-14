const invoke = window.__TAURI__?.core?.invoke;
export const isDesktop = typeof invoke === 'function';

export async function pickFolder() {
  if (!isDesktop) return null;
  return invoke('pick_folder');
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
