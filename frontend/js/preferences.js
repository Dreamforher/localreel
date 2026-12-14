import { syncSelect } from './select-menu.js';
import { icon } from './icons.js';
import { $, btn, settingRow } from './ui.js';

const html = document.documentElement;
const prefs = $('#preferences');
const controls = [prefs];
const theme = $('#theme');
theme.onclick = toggleTheme;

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
    clone.replaceChildren(
      settingRow('外观主题', '切换片库与资料面板的明暗。', toggle),
      settingRow('影片布局', '以封面网格或列表浏览。', control(clone, 'view')),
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
  const dark = localStorage.getItem('theme') === 'dark';
  const density = localStorage.getItem('density') || 'normal';
  const concealed = localStorage.getItem('conceal') === 'true';
  const list = localStorage.getItem('view') === 'list';
  html.dataset.theme = dark ? 'dark' : 'light';
  theme.title = dark ? '切换浅色模式' : '切换暗色模式';
  theme.setAttribute('aria-label', theme.title);
  theme.replaceChildren(icon(dark ? 'sun' : 'moon'));
  for (const toggle of document.querySelectorAll('[data-pref="theme"]')) {
    toggle.replaceChildren(icon(dark ? 'sun' : 'moon'), theme.title);
  }
  html.dataset.density = density;
  html.classList.toggle('concealed', concealed);
  $('#cards').classList.toggle('compact', list);
  const resume = $('#playback input[data-setting=autoResume]');
  if (resume) resume.checked = autoResume();
  for (const group of controls) {
    control(group, 'density').value = density;
    control(group, 'view').value = list ? 'list' : 'grid';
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
