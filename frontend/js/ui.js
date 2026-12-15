import { icon } from './icons.js';

export const $ = s => document.querySelector(s);

export { state } from './store.js';

export function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

export function downloadMovie(id) {
  const link = el('a');
  link.href = '/api/videos/' + id + '/download';
  link.download = '';
  link.click();
}

export function notify(text) {
  const t = $('#toast');
  if (t.matches(':popover-open')) t.hidePopover();
  t.textContent = text;
  t.showPopover();
  clearTimeout(t.timer);
  t.timer = setTimeout(() => t.hidePopover(), 3000);
}

export async function copyText(text, title, container = document.body) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // LAN HTTP pages may not expose the async Clipboard API.
    const previous = document.activeElement;
    const input = el('textarea');
    input.style.position = 'fixed';
    input.style.opacity = '0';
    input.value = text;
    container.append(input);
    input.focus({ preventScroll: true });
    input.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch {
      // Some browsers block both clipboard APIs.
    } finally {
      input.remove();
      previous?.focus({ preventScroll: true });
    }
    if (!copied) {
      prompt(title, text);
      return notify('自动复制不可用，请手动复制');
    }
  }
  notify('已复制');
}

export const safe = fn => async (...args) => {
  try {
    return await fn(...args);
  } catch (e) {
    notify(e.message);
  }
};

export function btn(text, fn, cls, glyph) {
  const b = el('button', text, cls);
  if (glyph) b.prepend(icon(glyph));
  b.type = 'button';
  b.onclick = safe(fn);
  return b;
}

// A host adapter returns decoded values and rejects with an Error carrying status.
let transport = httpTransport;
export function setTransport(adapter = httpTransport) {
  transport = adapter;
}

export async function api(path, method = 'GET', data, options = {}) {
  return transport(path, method, data, options);
}

async function httpTransport(path, method, data, options) {
  const r = await fetch('/api/' + path, {
    method,
    headers: data === undefined ? {} : { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
    ...options,
  });
  if (r.status === 401) {
    location.replace('/');
    throw Error('请登录');
  }
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    const error = Error(typeof body.detail === 'string' ? body.detail : '请求失败 ' + r.status);
    error.status = r.status;
    throw error;
  }
  return r.json();
}

export function dialog(title, onClose, { modal = true } = {}) {
  const d = el('dialog');
  const head = el('div', undefined, 'bar');
  head.append(el('h2', title), btn('关闭', onClose || (() => d.close()), 'close', 'close'));
  if (onClose) d.addEventListener('cancel', e => {
    if (e.defaultPrevented) return;
    e.preventDefault();
    safe(onClose)(e);
  });
  d.append(head);
  document.body.append(d);
  d.setAttribute('aria-label', title);
  if (modal) {
    d.showModal();
  } else {
    // Fullscreen promotes html above modal dialogs. Keep the player in normal DOM.
    const previous = document.activeElement;
    const parent = previous.closest('dialog:modal');
    if (parent) {
      // Suspend duplicate review without running its teardown.
      parent.addEventListener('close', e => e.stopImmediatePropagation(), { capture: true, once: true });
      parent.close();
    }
    const background = document.querySelectorAll('body > :not(dialog, #toast, [inert])');
    for (const node of background) node.inert = true;
    d.setAttribute('aria-modal', 'true');
    d.show();
    head.querySelector('button').focus({ preventScroll: true });
    function escape(e) {
      if (!d.open || e.key !== 'Escape' || e.defaultPrevented || e.isComposing || $('dialog:modal')) return;
      e.preventDefault();
      if (!e.repeat && d.dispatchEvent(new CustomEvent('cancel', { cancelable: true, detail: e }))) d.close();
    }
    document.addEventListener('keydown', escape);
    d.addEventListener('close', () => {
      document.removeEventListener('keydown', escape);
      for (const node of background) node.inert = false;
      if (parent?.isConnected) parent.showModal();
      previous.focus({ preventScroll: true });
    }, { once: true });
  }
  d.addEventListener('close', () => d.remove(), { once: true });
  return d;
}

export function promptDialog({ title, label, value = '', suffix = '', action, submit }) {
  let pending = false;
  let result;
  const close = () => { if (!pending) box.close(); };
  const box = dialog(title, close);
  box.className = 'prompt-dialog';
  const form = el('form');
  const wrap = el('label', label);
  const input = el('input');
  input.value = value;
  const line = el('span', undefined, 'prompt-line');
  line.append(input);
  if (suffix) line.append(el('span', suffix, 'file-extension'));
  wrap.append(line);
  input.setAttribute('aria-label', label);
  input.autocomplete = 'off';
  const error = el('small', '', 'field-error');
  error.setAttribute('role', 'alert');
  error.id = 'prompt-error';
  input.setAttribute('aria-describedby', error.id);
  const actions = el('div', undefined, 'dialog-actions');
  const save = el('button', action, 'btn-primary');
  const cancel = btn('取消', close);
  actions.append(cancel, save);
  form.append(wrap, error, actions);
  input.oninput = () => {
    error.textContent = '';
    input.removeAttribute('aria-invalid');
  };
  function setPending(value) {
    pending = input.readOnly = value;
    for (const button of box.querySelectorAll('button')) button.disabled = value;
  }
  form.onsubmit = async event => {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    try {
      result = await submit(input.value);
      box.close();
    } catch (e) {
      error.textContent = e.message;
      input.setAttribute('aria-invalid', 'true');
      input.focus({ preventScroll: true });
    } finally {
      setPending(false);
    }
  };
  box.append(form);
  input.focus({ preventScroll: true });
  input.select();
  return new Promise(resolve => box.addEventListener('close', () => resolve(result), { once: true }));
}

export function settingRow(title, description, ...controls) {
  const row = el('div', '', 'setting-row');
  const info = el('div');
  info.append(el('strong', title));
  if (description) info.append(typeof description === 'string' ? el('small', description) : description);
  const actions = el('div', '', 'row-controls');
  actions.append(...controls);
  row.append(info, actions);
  return row;
}

export function field(label, value = '') {
  const wrap = el('label', label);
  const input = el('input');
  input.value = value;
  wrap.append(input);
  return [wrap, input];
}

export const change = () => document.dispatchEvent(new Event('refresh'));
export const emit = (type, detail) => document.dispatchEvent(new CustomEvent(type, { detail }));

export function bytes(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < 4) {
    n /= 1024;
    i++;
  }
  return Number(n.toFixed(1)) + ' ' + units[i];
}

export function time(n) {
  const total = Math.max(0, Math.floor(n || 0));
  const pad = value => String(value).padStart(2, '0');
  const minutes = Math.floor(total / 60);
  const start = minutes < 60 ? minutes : Math.floor(minutes / 60) + ':' + pad(minutes % 60);
  return start + ':' + pad(total % 60);
}
