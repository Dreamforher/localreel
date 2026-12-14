document.documentElement.dataset.theme = localStorage.getItem('theme') || 'light';
document.querySelector('form').onsubmit = async e => {
  e.preventDefault();
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: document.querySelector('input').value }),
    });
    if (!r.ok) {
      throw Error((await r.json()).detail);
    }
    location.replace('/');
  } catch (err) {
    document.querySelector('[role=alert]').textContent = err.message;
  }
};
