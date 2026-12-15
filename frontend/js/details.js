import { bytes, el, time } from './ui.js';

export function specs(panel, video) {
  const card = el('div', '', 'detail-card specs');
  const chips = el('div', '', 'spec-chips');
  const path = el('p', video.root_path + '/' + video.rel_path);
  const stats = el('small');
  const cinema = panel.classList.contains('player-info');
  const values = [
    ['文件大小', bytes(video.size_bytes)],
    ['时长', video.duration_sec ? time(video.duration_sec) : '未知时长'],
    ['分辨率', video.width && video.height ? video.width + '×' + video.height : '未知分辨率'],
    ['视频编码', video.video_codec],
    ['音频编码', video.audio_codec],
  ];
  for (const [title, value] of values) {
    if (!value && !cinema) continue;
    const chip = el('span', value || '未知');
    if (cinema) chip.prepend(el('small', title));
    chip.title = title;
    chips.append(chip);
  }
  if (cinema) {
    const history = el('div');
    history.append(el('small', '播放记录'), stats);
    chips.append(history);
    card.append(el('h3', '媒体规格'), chips, el('strong', video.root_name), path);
  } else {
    card.append(el('strong', video.root_name), chips, path, stats);
  }
  panel.append(card);
  function updateStats() {
    const last = video.last_played_at ? new Date(video.last_played_at).toLocaleString() : '尚未播放';
    stats.textContent = '播放 ' + video.play_count + ' 次 · ' + last;
  }
  updateStats();
  return updateStats;
}
