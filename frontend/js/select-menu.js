import { icon } from './icons.js';
import { btn, el } from './ui.js';

let active;
let serial = 0;
const refresh = new WeakMap();

function choose(select, value) {
  if (select.disabled || select.value === value) return;
  select.value = value;
  select.dispatchEvent(new Event('input', { bubbles: true }));
  select.dispatchEvent(new Event('change', { bubbles: true }));
}

export function syncSelect(select) {
  refresh.get(select)?.();
}

// Keep the original form control, including its labels, name and reset behavior.
export function enhanceSelect(select) {
  if (refresh.has(select) || select.matches('.player-info .score select')) return;
  const segmented = select.hasAttribute('data-segments');
  const box = el('span', '', segmented ? 'segments' : 'select-box');
  const title = select.getAttribute('aria-label') || select.labels[0]?.firstChild.textContent.trim() || select.name;
  select.before(box);
  box.append(select);
  select.tabIndex = -1;
  select.setAttribute('aria-hidden', 'true');
  let update;
  if (segmented) {
    box.setAttribute('role', 'group');
    box.title = title;
    const buttons = Array.from(select.options, option => {
      const b = btn(option.label, () => choose(select, option.value));
      b.dataset.value = option.value;
      if (option.dataset.icon) b.prepend(icon(option.dataset.icon));
      box.append(b);
      return b;
    });
    select.onclick = event => {
      event.preventDefault();
      buttons[select.selectedIndex]?.focus({ preventScroll: true });
    };
    update = () => buttons.forEach(b => {
      b.setAttribute('aria-pressed', b.dataset.value === select.value);
      b.disabled = select.disabled;
    });
  } else {
    const trigger = el('span', '', 'select-trigger');
    const value = el('span');
    trigger.title = title;
    trigger.setAttribute('role', 'combobox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.append(value, icon('down'));
    box.append(trigger);
    select.onfocus = () => trigger.focus({ preventScroll: true });
    select.onclick = event => {
      event.preventDefault();
      if (!select.disabled && active?.trigger !== trigger) open(select, trigger, title);
    };
    update = () => {
      value.textContent = select.selectedOptions[0]?.label || '请选择';
      trigger.tabIndex = select.disabled ? -1 : 0;
      trigger.setAttribute('aria-disabled', select.disabled);
    };
    trigger.onclick = event => {
      event.preventDefault();
      if (active?.trigger === trigger) active.close();
      else if (!select.disabled) open(select, trigger, title);
    };
    trigger.onkeydown = event => {
      if (select.disabled || !['Enter', ' ', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      if (active?.trigger !== trigger) {
        open(select, trigger, title);
        if (event.key === 'Enter' || event.key === ' ') return;
      }
      active?.move(event.key);
    };
  }
  refresh.set(select, update);
  new MutationObserver(update).observe(select, { attributes: true, childList: true, subtree: true });
  select.addEventListener('change', update);
  select.form?.addEventListener('reset', () => queueMicrotask(update));
  update();
}

function open(select, trigger, title) {
  active?.close();
  const list = el('div', '', 'select-menu');
  list.id = 'choices-' + ++serial;
  list.popover = 'manual';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', title);
  // A non-focusable option otherwise moves focus to the modal dialog on
  // mousedown. The outside focus handler would remove it before click.
  list.addEventListener('mousedown', event => {
    if (event.target.closest('[role=option]')) event.preventDefault();
  });
  // Nest in the same top-layer owner so interaction doesn't dismiss the filter panel.
  const owner = select.closest('[popover],dialog') || document.body;
  owner.append(list);
  const options = [];
  let previous;
  for (const option of select.options) {
    if (option.hidden) continue;
    const group = option.closest('optgroup');
    if (group && group !== previous) list.append(el('small', group.label));
    previous = group;
    const row = el('div', option.label);
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', option.selected);
    list.append(row);
    if (option.disabled || group?.disabled) {
      row.setAttribute('aria-disabled', 'true');
      continue;
    }
    row.id = list.id + '-' + options.length;
    row.onclick = () => {
      close();
      trigger.focus({ preventScroll: true });
      choose(select, option.value);
    };
    options.push(row);
  }
  if (!options.length) return list.remove();
  const abort = new AbortController();
  const listen = (node, name, fn) => node.addEventListener(name, fn, { capture: true, signal: abort.signal });
  function close() {
    abort.abort();
    list.remove();
    trigger.setAttribute('aria-expanded', 'false');
    trigger.removeAttribute('aria-controls');
    trigger.removeAttribute('aria-activedescendant');
    active = null;
  }
  let index = Math.max(0, options.findIndex(row => row.ariaSelected === 'true'));
  function move(key) {
    if (key === 'Enter' || key === ' ') return options[index].click();
    options[index].classList.remove('highlight');
    if (key === 'Home') index = 0;
    if (key === 'End') index = options.length - 1;
    if (key === 'ArrowDown') index = Math.min(options.length - 1, index + 1);
    if (key === 'ArrowUp') index = Math.max(0, index - 1);
    const row = options[index];
    trigger.setAttribute('aria-activedescendant', row.id);
    row.classList.add('highlight');
    row.scrollIntoView({ block: 'nearest' });
  }
  active = { trigger, move, close };
  trigger.focus({ preventScroll: true });
  trigger.setAttribute('aria-expanded', 'true');
  trigger.setAttribute('aria-controls', list.id);
  list.showPopover();
  const r = trigger.getBoundingClientRect();
  const below = innerHeight - r.bottom - 14;
  const above = r.top - 14;
  list.style.minWidth = Math.min(innerWidth - 16, Math.max(152, r.width)) + 'px';
  const up = below < list.offsetHeight && above > below;
  list.style.maxHeight = Math.max(80, Math.min(324, up ? above : below)) + 'px';
  list.style.left = Math.max(8, Math.min(r.left, document.documentElement.clientWidth - list.offsetWidth - 8)) + 'px';
  list.style.top = Math.max(8, up ? r.top - list.offsetHeight - 6 : r.bottom + 6) + 'px';
  move();
  const outside = e => {
    if (!trigger.contains(e.target) && !list.contains(e.target)) close();
  };
  listen(document, 'pointerdown', outside);
  listen(document, 'focusin', outside);
  listen(window, 'resize', close);
  // Scrolling a nested pane to reveal the trigger can queue a scroll event
  // that arrives after click. Dismiss only if the anchor actually moved.
  listen(document, 'scroll', e => {
    if (list.contains(e.target)) return;
    const current = trigger.getBoundingClientRect();
    if (current.left !== r.left || current.top !== r.top) close();
  });
  listen(owner, 'beforetoggle', e => { if (e.target === owner) close(); });
  listen(document, 'keydown', e => {
    if (e.key !== 'Escape') return;
    e.preventDefault();
    e.stopPropagation();
    close();
  });
}

// Secondary dialogs, rating editors and batch operations insert controls on demand.
export function installMenus() {
  document.querySelectorAll('select').forEach(enhanceSelect);
  new MutationObserver(records => {
    for (const record of records) for (const node of record.addedNodes) {
      if (node.nodeType !== 1) continue;
      if (node.matches('select')) enhanceSelect(node);
      else if (node.childElementCount) node.querySelectorAll('select').forEach(enhanceSelect);
    }
    if (active && !active.trigger.isConnected) active.close();
  }).observe(document.body, { childList: true, subtree: true });
}
