import { syncSelect } from './select-menu.js';
import { icon } from './icons.js';
import { $, btn, change, el, settingRow } from './ui.js';

const html = document.documentElement;
const prefs = $('#preferences');
const controls = [prefs];
const layouts = ['grid', 'wall', 'list'];
let smartId;
const layoutKey = id => 'smartLayout:' + id;

export function smartLayout(id) {
  const layout = localStorage.getItem(layoutKey(id));
  return layouts.includes(layout) ? layout : '';
}

export function bindLayout(id, layout) {
  if (layouts.includes(layout)) localStorage.setItem(layoutKey(id), layout);
  else localStorage.removeItem(layoutKey(id));
  sync();
}

export function useLayout(id) {
  smartId = id;
  sync();
}

export function defaultView() {
  return localStorage.getItem('defaultView') || 'all';
}

export function syncDefaults(lists) {
  const select = $('#defaultViewChoice');
  const choices = [['all', '全部影片'], ['recent', '最近播放'], ['favorites', '我的收藏'],
    ...lists.map(list => ['smart:' + list.id, list.name])];
  if (!choices.some(([key]) => defaultView() === key)) localStorage.removeItem('defaultView');
  select.replaceChildren(...choices.map(([value, label]) => new Option(label, value)));
  select.value = defaultView();
  syncSelect(select);
}

const theme = $('#theme');
theme.onclick = toggleTheme;
const system = matchMedia('(prefers-color-scheme: dark)');
system.addEventListener('change', () => {
  if (localStorage.getItem('theme') === 'auto') sync();
});

function preference(key, title, choices, fallback) {
  const select = el('select');
  select.id = key + 'Choice';
  select.setAttribute('aria-label', title);
  for (const [value, label] of choices) select.add(new Option(label, value));
  select.value = localStorage.getItem(key) || fallback;
  select.onchange = () => {
    localStorage.setItem(key, select.value);
    sync();
    if (key === 'pageSize') change();
  };
  return select;
}

export const autoResume = () => localStorage.getItem('autoResume') !== 'false';

function toggleTheme() {
  localStorage.setItem('theme', html.dataset.theme === 'dark' ? 'light' : 'dark');
  sync();
}

export function preferences(container) {
  const clone = prefs.cloneNode(true);
  clone.removeAttribute('id');
  clone.className = 'preferences';
  const toggle = btn('', toggleTheme);
  toggle.dataset.pref = 'theme';
  clone.prepend(toggle);
  for (const input of clone.querySelectorAll('[id]')) {
    input.dataset.pref = input.id;
    input.removeAttribute('id');
  }
  if (container.closest('#appearance')) {
    const density = control(clone, 'density');
    density.setAttribute('aria-label', '网格密度');
    control(clone, 'view').setAttribute('aria-label', '影片布局');
    const conceal = control(clone, 'conceal').parentElement;
    const extended = el('input', '', 'switch');
    extended.type = 'checkbox';
    extended.setAttribute('aria-label', '随机播放包含扩展格式');
    extended.checked = localStorage.getItem('includeExtended') === 'true';
    extended.onchange = () => localStorage.setItem('includeExtended', extended.checked);
    clone.replaceChildren(
      settingRow('外观主题', '切换片库与资料面板的明暗。', toggle),
      settingRow('主题模式', '跟随系统时会自动切换明暗。',
        preference('theme', '主题模式', [['auto', '跟随系统'], ['light', '浅色'], ['dark', '深色']], 'light')),
      settingRow('每页加载数', '片库每次加载的影片数。',
        preference('pageSize', '每页加载数', [24, 48, 96].map(n => [n, n + ' 部']), '48')),
      settingRow('随机播放包含扩展格式', '允许随机播放 MKV / M4V，播放能力取决于设备。', extended),
      settingRow('默认启动视图', '在本机打开片库时显示。', preference('defaultView', '默认启动视图', [], 'all')),
      settingRow('影片布局', '以网格、照片墙或列表浏览。', control(clone, 'view')),
      settingRow('网格密度', '调整每行显示的影片数量。', density),
      settingRow('封面显示', clone.querySelector('small'), conceal),
      settingRow('播放进度', clone.querySelector('.resume-help'), control(clone, 'autoResume').parentElement)
    );
  }
  container.append(clone);
  controls.push(clone);
  bind(clone);
  sync();
}

function control(group, name) {
  return group.querySelector('#' + name + ', [data-pref="' + name + '"]');
}

export function sync() {
  const mode = localStorage.getItem('theme') || 'light';
  const dark = mode === 'dark' || (mode === 'auto' && system.matches);
  const choice = $('#themeChoice');
  if (choice) {
    choice.value = mode;
    syncSelect(choice);
  }
  const density = localStorage.getItem('density') || 'normal';
  const concealed = localStorage.getItem('conceal') === 'true';
  const preferred = (smartId && smartLayout(smartId)) || localStorage.getItem('view');
  const layout = layouts.includes(preferred) ? preferred : 'grid';
  html.dataset.theme = dark ? 'dark' : 'light';
  theme.title = dark ? '切换浅色模式' : '切换暗色模式';
  theme.setAttribute('aria-label', theme.title);
  theme.replaceChildren(icon(dark ? 'sun' : 'moon'));
  for (const toggle of document.querySelectorAll('[data-pref="theme"]')) {
    toggle.replaceChildren(icon(dark ? 'sun' : 'moon'), theme.title);
  }
  html.dataset.density = density;
  html.classList.toggle('concealed', concealed);
  $('#cards').classList.toggle('compact', layout === 'list');
  $('#cards').classList.toggle('wall', layout === 'wall');
  const resume = $('#playback input[data-setting=autoResume]');
  if (resume) resume.checked = autoResume();
  for (const group of controls) {
    control(group, 'density').value = density;
    control(group, 'view').value = layout;
    syncSelect(control(group, 'view'));
    syncSelect(control(group, 'density'));
    control(group, 'conceal').checked = concealed;
    control(group, 'autoResume').checked = autoResume();
  }
}

function bind(group) {
  control(group, 'autoResume').onchange = e => {
    localStorage.setItem('autoResume', e.target.checked);
    sync();
  };
  control(group, 'view').onchange = e => {
    if (smartId && smartLayout(smartId)) {
      bindLayout(smartId, e.target.value);
      const select = $('#smart-layout');
      if (select) {
        select.value = e.target.value;
        syncSelect(select);
      }
      return;
    }
    localStorage.setItem('view', e.target.value);
    sync();
  };
  control(group, 'density').onchange = e => {
    localStorage.setItem('density', e.target.value);
    sync();
  };
  control(group, 'conceal').onchange = e => {
    const concealed = e.target.checked;
    localStorage.setItem('conceal', concealed);
    for (const cover of document.querySelectorAll('.cover')) {
      cover.classList.toggle('masked', concealed);
      const name = cover.closest('article').querySelector('.filename').textContent;
      cover.setAttribute('aria-label', (concealed ? '显示封面 ' : '播放 ') + name);
    }
    sync();
  };
}

bind(prefs);
preferences($('#mobile-tools'));
