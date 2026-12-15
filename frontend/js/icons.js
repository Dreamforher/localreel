// Geometry is local and static. Library titles and paths never enter the SVG markup.
const paths = {
  maximize: 'M5 5h14v14H5z',
  unmaximize: 'M5 8h11v11H5zM8 8V5h11v11h-3',
  upload: 'M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6',
  download: 'M12 3v12m-5-5 5 5 5-5M4 15v6h16v-6',
  pause: 'M6 4h4v16H6zM14 4h4v16h-4z',
  volume: 'M3 9h4l5-5v16l-5-5H3zM16 8q4 4 0 8M19 5q7 7 0 14',
  mute: 'M3 9h4l5-5v16l-5-5H3zM16 9l6 6m0-6-6 6',
  fullscreen: 'M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6',
  pip: 'M2 4h20v16H2zM11 11h8v6h-8Z',
  subtitles: 'M2 5h20v14H2zM5 11h4m3 0h7M5 15h8m3 0h3',
  adjust: 'M4 6h6m4 0h6M4 12h1m4 0h11M4 18h11m4 0h1M10 4h4v4h-4zM5 10h4v4H5zM15 16h4v4h-4z',
  more: 'M4 12a1 1 0 1 0 2 0 1 1 0 1 0-2 0m7 0a1 1 0 1 0 2 0 1 1 0 1 0-2 0m7 0a1 1 0 1 0 2 0 1 1 0 1 0-2 0',
  info: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 11v6M12 7.25v.25',
  hash: 'M10 3 6 21M18 3l-4 18M4 9h17M3 15h17',
  grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  play: 'M6 5.6C6 4 7.7 3.1 9.1 3.9L20 10.3C21.3 11.1 21.3 12.9 20 13.7L9.1 20.1C7.7 20.9 6 20 6 18.4Z',
  resume: 'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 0 1 19 0M10 8l6 4-6 4z',
  clock: 'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 0 1 19 0M12 6.5V12l4 2.5',
  heart: 'M12 21C10 19 2 14 2 8.5 2 3 9 1 12 6.5 15 1 22 3 22 8.5 22 14 14 19 12 21Z',
  folder: 'M2 6q0-2 2-2h5l2.5 3H20q2 0 2 2v9q0 2-2 2H4q-2 0-2-2z',
  drive: 'M2 14l3-9h14l3 9v5H2zM2 14h20m-4 2.5h.1',
  trash: 'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7',
  copies: 'M3 15V3h14v4M7 8h14v13H7zM12 12l5 2.5-5 2.5z',
  restore: 'M3 4v6h6M3 10a9 9 0 1 1 2 8M12 7v5l3 2',
  film: 'M3 4h18v16H3zM7 4v16M17 4v16M3 9h4m10 0h4M3 15h4m10 0h4',
  sidebar: 'M5 3.5h14q2 0 2 2v13q0 2-2 2H5q-2 0-2-2v-13q0-2 2-2ZM9 4v16',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6',
  shuffle: 'M3 6h2c7 0 7 12 14 12h2m-3-3 3 3-3 3M3 18h2q2 0 4-2.5M15 8q2-2 4-2h2m-3-3 3 3-3 3',
  qr: 'M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM14 14h3v3h4m-7 0v4h3m4 0h.1M21 13h.1',
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M21 14A9 9 0 0 1 10 3a9.2 9.2 0 1 0 11 11Z',
  settings: 'M10 2h4l.7 2.5 2.2 1.3 2.5-.6 2 3.5-1.8 1.9v2.8l1.8 1.9-2 3.5-2.5-.6-2.2 1.3L14 22h-4l-.7-2.5-2.2-1.3-2.5.6-2-3.5 1.8-1.9v-2.8L2.6 8.7l2-3.5 2.5.6 2.2-1.3ZM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0',
  density: 'M3 4h7v7H3zM14 4h7v7h-7zM3 15h7m4 0h7M3 19h7m4 0h7',
  list: 'M4 5h.1M4 12h.1M4 19h.1M9 5h12M9 12h12M9 19h12',
  refresh: 'M21 4v6h-6M3 20v-6h6M21 10a9.2 9.2 0 0 0-17-3M3 14a9.2 9.2 0 0 0 17 3',
  plus: 'M12 4v16M4 12h16',
  minus: 'M5 12h14',
  close: 'M6 6l12 12M18 6 6 18',
  down: 'M6 9l6 6 6-6',
  up: 'M6 15l6-6 6 6',
  left: 'M20 12H4m7-7-7 7 7 7',
  right: 'M4 12h16m-7-7 7 7-7 7',
  screen: 'M3 5h18v14H3zM6 12h12m-3-3 3 3-3 3M9 9l-3 3 3 3',
  panel: 'M3 4h18v16H3zM15 4v16',
  tag: 'M3 3h9l10 10-9 9L3 12zM9 8a1 1 0 1 1-2 0 1 1 0 0 1 2 0',
  edit: 'M4 16 17 3l4 4L8 20l-5 1zM14 6l4 4',
  star: 'M12 2l3 6.5 7 .9-5.1 5 1.2 7L12 18l-6.1 3.4 1.2-7L2 9.4l7-.9z',
  copy: 'M8 8h13v13H8zM16 5V3H3v13h2',
  shield: 'M12 2 3.5 5v6q0 7 8.5 11 8.5-4 8.5-11V5zM8.5 11.5l2.5 2.6 5-5',
  check: 'M3 4h18v16H3zM8 12l3 3 5-6',
  photo: 'M3 4h18v16H3zM3 17l5-5 4 4 4-5 5 5M16 8h.2',
  people: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M4 21a8 7 0 0 1 16 0M3 7V3h4m10 0h4v4',
};

const ns = 'http://www.w3.org/2000/svg';
export function icon(name) {
  const svg = document.createElementNS(ns, 'svg');
  const attrs = {
    class: 'icon', viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    'stroke-width': '1.75', 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
    'aria-hidden': 'true', 'data-icon': name,
  };
  for (const [key, value] of Object.entries(attrs)) svg.setAttribute(key, value);
  if (name === 'play') {
    svg.setAttribute('fill', 'currentColor');
    svg.setAttribute('stroke', 'none');
  }
  const path = document.createElementNS(ns, 'path');
  path.setAttribute('d', paths[name]);
  svg.append(path);
  return svg;
}

for (const node of document.querySelectorAll('[data-glyph]')) {
  node.prepend(icon(node.dataset.glyph));
}
