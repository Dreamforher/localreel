import { $, api, btn, copyText, dialog, el, field, notify, safe, settingRow } from './ui.js';

function logoutButton() {
  return btn('退出登录', async () => {
    await api('auth/logout', 'POST');
    location.replace('/');
  });
}
const logout = logoutButton();
logout.hidden = true;
$('#secondary').append(logout);

async function status() {
  const auth = await api('auth/status');
  logout.hidden = !auth.enabled;
  return auth;
}

export async function passwordPanel(d) {
  const a = await status();
  d.replaceChildren(el('h3', '访问密码'));
  if (a.enabled) d.append(settingRow('登录状态', '退出当前浏览器的登录。', logoutButton()));
  if (a.environment) {
    d.append(el('p', '密码由主机环境变量 APP_PASSWORD 管理'));
    return;
  }
  const [label, password] = field(a.enabled ? '新访问密码' : '设置访问密码');
  password.type = 'password';
  password.autocomplete = 'new-password';
  d.append(settingRow(a.enabled ? '页面密码已启用' : '当前免密访问',
    '密码适用于所有访问片库的设备。', label,
    btn(a.enabled ? '修改密码' : '启用密码', async () => {
      if (!password.value) throw Error('请输入密码');
      await api('settings/password', 'POST', { password: password.value });
      await passwordPanel(d);
      notify('密码已保存');
    }, 'btn-primary')
  ));
  if (a.enabled) {
    d.append(settingRow('免密访问', '允许局域网设备直接管理影片。',
      btn('关闭访问密码', async () => {
        if (confirm('允许局域网设备免密码管理影片？')) {
          await api('settings/password', 'POST', { password: '' });
          await passwordPanel(d);
          notify('已关闭密码');
        }
      }, 'btn-danger')
    ));
  }
}

function qr(select) {
  const img = el('img');
  img.alt = '局域网访问二维码';
  img.src = '/api/network/qrcode?url=' + encodeURIComponent(select.value);
  return img;
}

export async function network(container, inline = false) {
  const n = await api('network/info');
  const select = el('select');
  select.setAttribute('aria-label', '共享地址');
  for (const url of n.urls.length ? n.urls : [n.local]) select.add(new Option(url, url));
  const other = document.querySelector('#network select');
  if (other && [...select.options].some(o => o.value === other.value)) select.value = other.value;
  const copy = container => copyText(select.value, '复制共享地址', container);
  const hint = '请在同一 Wi-Fi 下扫码打开影片库。';
  const copyAddress = btn('复制地址', () => copy(container), 'btn-primary', 'copy');
  if (inline) {
    const code = el('div', '', 'qr');
    const update = () => code.replaceChildren(qr(select));
    select.onchange = () => {
      if (other) {
        other.value = select.value;
        other.dispatchEvent(new Event('change'));
      }
      update();
    };
    update();
    const details = el('div', '', 'address-tools');
    details.append(el('strong', '共享地址'), el('small', hint), select, copyAddress);
    container.replaceChildren(code, details);
  } else {
    container.replaceChildren(select, copyAddress, btn('二维码', () => {
      const box = dialog('扫码打开影片库');
      box.className = 'qr-dialog';
      box.append(qr(select), el('p', select.value), el('p', hint), btn('复制地址', () => copy(box), 'btn-primary'));
    }, '', 'qr'));
  }
}

safe(status)();
safe(network)($('#network'));
