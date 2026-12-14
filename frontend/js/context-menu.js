import { $, btn, el } from './ui.js';

const menu = el('div');
menu.id = 'context-menu';
menu.popover = 'manual';
menu.setAttribute('role', 'menu');
document.body.append(menu);
let opener;

function close() {
  if (!opener) return;
  const restore = document.activeElement === document.body || menu.contains(document.activeElement);
  menu.hidePopover();
  menu.replaceChildren();
  if (restore) opener.focus({ preventScroll: true });
  opener = null;
}

export function menuItem(glyph, label, action, { disabled = false, danger = false } = {}) {
  const item = btn(label, () => {
    close();
    return action();
  }, danger ? 'btn-danger' : '', glyph);
  item.setAttribute('role', 'menuitem');
  item.tabIndex = -1;
  item.disabled = disabled;
  return item;
}

function fit(point, size, extent) {
  return Math.max(8, Math.min(extent - size - 8, point + size + 8 > extent ? point - size : point));
}

export function showMenu(event, trigger, label, groups, heading = '') {
  event.preventDefault();
  close();
  $('[popover=""]:popover-open')?.hidePopover();
  opener = trigger;
  menu.setAttribute('aria-label', label);
  if (heading) menu.append(el('strong', heading));
  for (const group of groups) {
    if (!group.length) continue;
    if (menu.childElementCount) menu.append(el('hr'));
    menu.append(...group);
  }
  menu.showPopover();
  const anchor = trigger.getBoundingClientRect();
  const byKey = !event.clientX && !event.clientY;
  menu.style.left = fit(byKey ? anchor.left : event.clientX, menu.offsetWidth, innerWidth) + 'px';
  menu.style.top = fit(byKey ? anchor.bottom : event.clientY, menu.offsetHeight, innerHeight) + 'px';
  menu.scrollTop = 0;
  menu.querySelector('button:enabled').focus({ preventScroll: true });
}

menu.onkeydown = e => {
  const items = [...menu.querySelectorAll('button:enabled')];
  const i = items.indexOf(document.activeElement);
  const next = {
    ArrowUp: (i + items.length - 1) % items.length,
    ArrowDown: (i + 1) % items.length,
    Home: 0,
    End: items.length - 1,
  }[e.key];
  e.stopPropagation();
  if (next !== undefined) {
    e.preventDefault();
    items[next].focus();
  } else if (e.key === 'Escape' || e.key === 'Tab') {
    if (e.key === 'Escape') e.preventDefault();
    close();
  }
  // Native buttons activate on Enter and Space.
};

function dismissOutside(e) {
  if (opener && !e.composedPath().includes(menu)) close();
}
document.addEventListener('contextmenu', dismissOutside, true);
document.addEventListener('click', dismissOutside, true);
window.addEventListener('scroll', dismissOutside, true);
window.addEventListener('resize', close);
