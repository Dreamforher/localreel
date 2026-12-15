import { $, api, btn, bytes, change, dialog, el, emit, safe, time } from './ui.js';

const entry = $('#stats');
entry.onclick = safe(async () => {
  const sheet = dialog('统计洞察');
  sheet.className = 'insights';
  const body = el('div', '正在统计…');
  sheet.append(body);

  async function refresh() {
    const data = await api('stats/insights');
    const o = data.overview;
    const metrics = el('div', '', 'metrics');
    const candidates = data.large_unwatched;
    const reclaim = candidates.reduce((sum, v) => sum + v.size_bytes, 0);
    const largest = data.by_root[0]?.bytes || 0;
    const ratio = (n, total) => total ? 100 * n / total : 0;
    function meter(percent) {
      const track = el('div', '', 'meter');
      const fill = el('i');
      fill.style.width = percent + '%';
      track.append(fill);
      return track;
    }
    const watched = ratio(o.watched_count, o.total_videos);
    const space = ratio(reclaim, o.total_bytes);
    const rootShare = ratio(largest, o.total_bytes);
    for (const [label, value, detail, percent] of [
      ['片库总容量', bytes(o.total_bytes), o.total_videos + ' 部 · 最大目录占 ' + Math.round(rootShare) + '%', rootShare],
      ['已观看', o.watched_count + ' 部', '已看 ' + Math.round(watched) + '% · 估计完播 ' + data.estimated_completed + ' 部', watched],
      ['大体积未看 · 可整理', bytes(reclaim), candidates.length
        ? '最大 ' + candidates.length + ' 部 · 占片库 ' + Math.round(space) + '%' : '暂无未看影片', space],
    ]) {
      const cell = el('div');
      const caption = el('small', detail);
      if (label === '已观看') caption.title = '按有播放记录且断点归零的影片估算，可能包含回到开头的影片';
      cell.append(el('small', label), el('strong', value), meter(percent), caption);
      metrics.append(cell);
    }
    const summary = el('div', '', 'insight-summary');
    for (const item of ['总时长 ' + time(o.total_duration_sec), '播放 ' + o.total_play_count + ' 次',
      '看一半 ' + o.in_progress_count, '未看 ' + o.unwatched_count, '收藏 ' + o.favorites_count, '已标记 ' + o.tagged_count]) {
      summary.append(el('small', item));
    }
    const charts = el('div', '', 'charts');
    for (const [title, rows, key] of [
      ['目录占用', data.by_root, 'root_name'], ['格式占用', data.by_format, 'format'],
      ['热门标签', data.top_tags, 'name'],
    ]) {
      const chart = el('section');
      chart.append(el('h3', title));
      if (!rows.length) chart.append(el('small', '暂无数据'));
      for (const row of rows) {
        const bar = el('div', '', 'chart-row');
        const amount = row.bytes ?? row.count;
        const total = row.bytes == null ? o.total_videos : o.total_bytes;
        bar.append(el('span', row[key]), el('small', row.count + ' 部' +
          (row.bytes == null ? '' : ' · ' + bytes(row.bytes))), meter(ratio(amount, total)));
        chart.append(bar);
      }
      charts.append(chart);
    }
    body.replaceChildren(metrics, summary, charts);
    for (const [title, rows] of [
      ['大体积未看', data.large_unwatched], ['看一半', data.in_progress], ['低分积压', data.low_rated],
    ]) {
      const section = el('section');
      section.append(el('h3', title));
      if (!rows.length) section.append(el('small', '暂无影片'));
      for (const v of rows) {
        const row = el('div', '', 'candidate');
        const info = el('div');
        info.append(el('strong', v.filename), el('small', v.root_name + ' / ' + v.rel_path),
          el('small', [bytes(v.size_bytes), v.last_position_sec > 3 && '断点 ' + time(v.last_position_sec),
            v.rating && v.rating + ' 星'].filter(Boolean).join(' · ')));
        row.append(info, btn('播放', () => {
          sheet.close();
          emit('preview-video', v.id);
        }), btn('移入回收站', async () => {
          if (!confirm('将「' + v.filename + '」移入回收站？可在回收站还原。')) return;
          await api('videos/' + v.id, 'DELETE');
          change();
          await refresh();
        }));
        section.append(row);
      }
      body.append(section);
    }
  }
  await refresh();
});
entry.onkeydown = e => {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault();
    entry.click();
  }
};
