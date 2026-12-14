import { sync } from './preferences.js';
import { el, settingRow } from './ui.js';

export const rates = [0.5, 0.75, 1, 1.25, 1.5, 2, 3];
export const sizes = { small: '小', medium: '中', large: '大' };
export const positions = { low: '低', middle: '中', high: '高' };
const choices = (values, unit) => Object.fromEntries(values.map(n => [n, n + unit]));
const definitions = {
  autoResume: ['自动从上次断点续播', true, null, '关闭后从头播放，保留原断点。'],
  seekStep: ['常规快进 / 快退步长', 5, choices([3, 5, 10, 15, 30], ' 秒'), '方向键 ← / →，也用于双击触屏两侧。'],
  largeStep: ['大步快进 / 快退步长', 30, choices([15, 30, 60], ' 秒'), 'Shift + ← / →'],
  volumeStep: ['音量调节步长', 5, choices([5, 10], '%'), '方向键 ↑ / ↓，自动记忆音量和静音状态。'],
  wheel: ['画面滚轮行为', 'volume', { volume: '调节音量', seek: '快进快退', rate: '调节倍速', off: '关闭' }],
  clickPlay: ['单击播放或暂停', true],
  doubleFull: ['双击全屏', true],
  defaultRate: ['默认播放倍速', 1, rates.map(n => [n, n + 'x'])],
  rememberRate: ['跨片记住上次倍速', false, null, '启用时，优先使用上次手动选择的倍速。'],
  endAction: ['单部播完行为', 'next', { next: '顺播下一部', loop: '单曲循环', stop: '停在结尾' }],
  autoSubtitle: ['自动加载同名字幕', true, null, '仅查找影片同目录下的 SRT 和 VTT 文件。'],
  subtitleSize: ['默认字幕字号', 'medium', sizes],
  subtitlePosition: ['字幕底部位置', 'middle', positions],
};

export function pref(key) {
  const [, fallback, options] = definitions[key];
  const raw = localStorage.getItem(key);
  if (raw === null) return fallback;
  if (!options) return raw === 'true';
  const entries = Array.isArray(options) ? options : Object.entries(options);
  if (!entries.some(([value]) => String(value) === raw)) return fallback;
  return typeof fallback === 'number' ? Number(raw) : raw;
}

export function playbackSettings(card) {
  for (const [key, [name, , options, hint]] of Object.entries(definitions)) {
    const field = el(options ? 'select' : 'input');
    field.dataset.setting = key;
    field.setAttribute('aria-label', name);
    let control = field;
    if (options) {
      for (const [value, label] of Array.isArray(options) ? options : Object.entries(options)) {
        field.add(new Option(label, value));
      }
      field.value = pref(key);
    } else {
      field.type = 'checkbox';
      field.className = 'switch';
      field.checked = pref(key);
      control = el('label');
      control.append(field);
    }
    field.onchange = () => {
      localStorage.setItem(key, options ? field.value : field.checked);
      if (key === 'autoResume') sync();
    };
    card.append(settingRow(name, hint, control));
  }
}
