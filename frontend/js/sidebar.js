import { moveVideo } from './files.js';
import { closeInspector } from './inspector.js';
import { $, safe } from './ui.js';

const handle = $('#sidebar-resize');
const sidebar = $('#sidebar');
const storedWidth = Number(localStorage.getItem('sidebarWidth'));
function sizeRail(width) {
  const value = Math.min(380, Math.max(210, Math.round(width)));
  sidebar.style.setProperty('--sidebar-width', value + 'px');
  handle.setAttribute('aria-valuenow', value);
}
if (storedWidth) sizeRail(storedWidth);
else handle.setAttribute('aria-valuenow', 236);

function persistWidth() {
  localStorage.setItem('sidebarWidth', handle.getAttribute('aria-valuenow'));
}
handle.ondblclick = () => {
  sidebar.style.removeProperty('--sidebar-width');
  handle.setAttribute('aria-valuenow', sidebar.offsetWidth);
  localStorage.removeItem('sidebarWidth');
};
handle.onkeydown = event => {
  if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  sizeRail(sidebar.offsetWidth + (event.key === 'ArrowRight' ? 10 : -10));
  persistWidth();
};
let offset;
handle.onpointerdown = event => {
  if (event.button !== 0) return;
  offset = sidebar.offsetWidth - event.clientX;
  handle.setPointerCapture(event.pointerId);
};
handle.onpointermove = event => {
  if (handle.hasPointerCapture(event.pointerId)) sizeRail(event.clientX + offset);
};
handle.onlostpointercapture = persistWidth;

// Accept only a live drag from this library, never IDs supplied by other pages.
let dragged, hovered, expandTimer;
function clearTarget() {
  clearTimeout(expandTimer);
  if (hovered) delete hovered.dataset.drop;
  hovered = null;
}
function endDrag() {
  clearTarget();
  dragged = null;
}
document.addEventListener('card', ({ detail: { card, v } }) => {
  card.draggable = !!v.is_available && $('#selection').hidden;
  card.ondragstart = event => {
    if (!card.draggable || !$('#selection').hidden) return event.preventDefault();
    dragged = v;
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('application/x-rasbora-video', String(v.id));
  };
  card.ondragend = endDrag;
});

export function folderDropTarget(line, root, node, expand) {
  const allowed = () => dragged && $('#selection').hidden && root.is_available &&
    (root.id !== dragged.root_id || node.path !== dragged.folder_rel_path);
  line.ondragover = line.ondragenter = event => {
    if (!dragged) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = allowed() ? 'move' : 'none';
    if (hovered === line) return;
    clearTarget();
    hovered = line;
    line.dataset.drop = allowed() ? '移入此处' : '不可移入';
    if (root.is_available && line.querySelector('[aria-expanded="false"]')) {
      expandTimer = setTimeout(expand, 500);
    }
  };
  line.ondragleave = event => {
    if (hovered === line && !line.contains(event.relatedTarget)) clearTarget();
  };
  line.ondrop = safe(async event => {
    if (!dragged) return;
    event.preventDefault();
    const video = allowed() && dragged;
    endDrag();
    if (video && closeInspector()) await moveVideo(video.id, { root_id: root.id, folder: node.path });
  });
}
