'use strict';
(() => {
  const base = '/api/modules/autonomy/';
  const controls = [...document.querySelectorAll('[data-autonomy-action]')];
  const pageSize = 25;
  let offset = 0;
  let nextOffset = null;
  let loading = false;
  function notice(message) {
    $('autonomy-notice').textContent = message;
    $('autonomy-notice').hidden = !message;
  }
  function renderStatus(state) {
    const idle = state.state !== 'running' ? '助手未运行' :
      !state.idleEnabled ? '配置已关闭闲时触发' :
      state.paused ? '闲时触发已暂停' :
      state.sleeping ? '做梦后休眠' :
      !state.hasOrigin ? '等待主人 QQ 来信' : '活跃期';
    const details = [idle, '待触发闹钟 ' + state.pendingWakeups + ' / ' + state.wakeupMaxPending];
    if (state.hasOrigin && state.nextIdleAt) details.push('下次最早摸鱼 ' + date(state.nextIdleAt));
    $('autonomy-status').textContent = details.join('　·　');
    for (const control of controls) {
      const action = control.dataset.autonomyAction;
      control.disabled = action === 'pause' ? state.paused :
        action === 'resume' ? !state.paused :
        action === 'trigger-idle' ? state.state !== 'running' || !state.hasOrigin : false;
    }
  }
  async function loadList() {
    let page = await api(base + 'wakeups?offset=' + offset + '&limit=' + pageSize);
    if (!page.items.length && offset) {
      offset = 0;
      page = await api(base + 'wakeups?offset=0&limit=' + pageSize);
    }
    const list = $('autonomy-wakeup-list');
    list.replaceChildren();
    if (!page.items.length) list.append(node('p', '暂无待触发闹钟', 'muted'));
    for (const timer of page.items) {
      const row = node('div', undefined, 'recent-item');
      const text = node('div');
      const target = timer.target === 'think' ? '思考对话' : '常规对话';
      const when = new Date(timer.dueAt).toLocaleString('zh-CN', {timeZoneName: 'short'});
      text.append(node('strong', timer.note), node('p', when + ' · ' + target, 'muted'));
      row.append(text, button('取消闹钟', () => {
        if (window.confirm('取消闹钟「' + timer.note + '」？')) {
          refresh(() => api(base + 'wakeups/' + encodeURIComponent(timer.wakeupId), 'DELETE'), '已取消闹钟');
        }
      }));
      list.append(row);
    }
    nextOffset = page.nextOffset;
    $('autonomy-prev').hidden = offset === 0;
    $('autonomy-next').hidden = nextOffset === null;
  }
  async function refresh(action, success) {
    if (loading) return;
    loading = true;
    notice('');
    try {
      if (action) {
        try { await action(); notice(success); }
        catch (error) { notice(error.message); }
      }
      renderStatus(await api(base + 'status'));
      $('autonomy-actions').hidden = false;
      $('autonomy-wakeups').hidden = false;
      await loadList();
    } catch (error) {
      const inactive = ['handler_unavailable', 'module_not_found', 'service_unavailable'].includes(error.code);
      $('autonomy-status').textContent = inactive ? '可在模块管理中启用自主活动插件。' : error.message;
      $('autonomy-actions').hidden = true;
      $('autonomy-wakeups').hidden = true;
    } finally {
      loading = false;
    }
  }
  for (const control of controls) {
    control.onclick = () => refresh(() => api(base + control.dataset.autonomyAction, 'POST', {}), '操作已完成');
  }
  $('autonomy-refresh').onclick = () => refresh();
  $('autonomy-prev').onclick = () => { if (!loading) { offset = Math.max(0, offset - pageSize); refresh(); } };
  $('autonomy-next').onclick = () => { if (!loading && nextOffset !== null) { offset = nextOffset; refresh(); } };
  refresh();
})();
