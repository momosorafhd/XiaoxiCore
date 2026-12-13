(async function () {
  const base = globalThis.XIXI_ADMIN_BASE || '';
  const listEl = document.getElementById('cred-list');
  const form = document.getElementById('cred-form');
  const msgEl = document.getElementById('cred-msg');
  let csrf = '';

  async function ensureCsrf() {
    if (csrf) return csrf;
    const res = await fetch(base + '/v1/session', { credentials: 'same-origin', cache: 'no-store' });
    const data = await res.json().catch(() => ({}));
    csrf = data.csrf || data.csrfToken || data.csrf_token || '';
    return csrf;
  }

  async function req(path, opts = {}) {
    const method = (opts.method || 'GET').toUpperCase();
    const headers = { ...(opts.headers || {}) };
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-CSRF-Token'] = await ensureCsrf();
    }
    const res = await fetch(base + path, { credentials: 'same-origin', cache: 'no-store', ...opts, headers });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error?.message || data.message || ('HTTP ' + res.status));
    return data;
  }

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  async function load() {
    try {
      await ensureCsrf();
      const data = await req('/api/credentials');
      const items = data.items || [];
      if (!items.length) {
        listEl.innerHTML = '<p class="muted">尚未保存任何凭据。</p>';
        return;
      }
      listEl.innerHTML = items.map(it => {
        const dt = new Date(it.updated * 1000).toLocaleString();
        return `<div class="credential-row">
          <div class="credential-name"><strong><code>${esc(it.name)}</code></strong> <span class="muted">v${it.revision} · ${esc(dt)}</span><div class="muted">${esc(it.notes || '无备注')}</div></div>
          <button type="button" class="secondary" data-del="${esc(it.name)}">删除</button>
        </div>`;
      }).join('');
      listEl.querySelectorAll('[data-del]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const name = btn.getAttribute('data-del');
          if (!confirm('确认永久删除凭据 ' + name + '？')) return;
          msgEl.textContent = '删除中…';
          try {
            await req('/api/credentials/' + encodeURIComponent(name), { method: 'DELETE' });
            msgEl.textContent = '已删除 ' + name;
            load();
          } catch (e) {
            msgEl.textContent = '删除失败：' + e.message;
          }
        });
      });
    } catch (e) {
      listEl.textContent = '加载失败：' + e.message;
    }
  }

  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    msgEl.textContent = '保存中…';
    try {
      const body = {
        name: document.getElementById('cred-name').value.trim(),
        value: document.getElementById('cred-value').value,
        notes: document.getElementById('cred-notes').value.trim(),
      };
      await req('/api/credentials', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      document.getElementById('cred-value').value = '';
      msgEl.textContent = '已加密保存';
      load();
    } catch (e) {
      msgEl.textContent = '失败：' + e.message;
    }
  });

  load();
})();
