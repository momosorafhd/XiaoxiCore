'use strict';
(() => {
  const base = '/api/modules/assistant/';
  const actions = [...document.querySelectorAll('[data-action]')];
  const states = {running: '运行中', stopping: '停机中', not_started: '未启动'};
  const work = {chat: '处理消息', dream: '做梦整理', handoff: '换聊整理', startup_unread: '启动补收'};
  const doneNotes = {
    start: '已启动助手。',
    stop: '已请求停止接收。',
    handoff: '已安排对话换聊。',
    'think-handoff': '已重置思考会话，将在下次唤醒时新建。',
    dream: '已安排做梦整理。',
    'startup-unread': '已开始重新补收。',
  };
  let busy = false, refreshing = false, promptLoaded = false;
  let actionError = '', actionNotice = '';
  function describe(error) {
    return typeof error === 'string' ? error : error?.message || error?.code || '';
  }
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const state = await api(base + 'status');
      $('assistant-state').textContent = states[state.state] || state.state;
      $('assistant-session').textContent = '常规会话　' + (state.session_id || '尚无会话');
      const thinking = state.think_running ? '　·　处理中' : '';
      const thinkQueue = state.think_queue_depth ? '　·　排队 ' + state.think_queue_depth + ' 条' : '';
      $('assistant-think-session').textContent =
        '思考会话　' + (state.think_session_id || '下次唤醒时创建') + thinking + thinkQueue;
      $('assistant-work').textContent = (work[state.activity] || state.activity || '空闲') +
        '　·　排队消息 ' + state.queue_depth + ' 条　·　上次做梦 ' + date(state.last_dream_at);
      const sent = state.last_delivery;
      const statesOfSend = {sent:'已发送',silent:'主动静默',unknown:'发送待核实',failed:'处理失败',interrupted:'已中断'};
      if(sent) $('assistant-work').textContent += '　·　最近一轮 ' + (statesOfSend[sent.state] || sent.state) + '，确认发出 ' + sent.confirmed + ' 条';
      if(state.delivery_counts?.unknown) $('assistant-work').textContent += '　·　历史发送待核实 ' + state.delivery_counts.unknown + ' 条';
      if(state.last_attachment_warning) $('assistant-work').textContent += '　·　最近一次图片异常 ' + date(state.last_attachment_warning.at) + ' ' + state.last_attachment_warning.message;
      const error = actionError || describe(state.last_error) || describe(state.last_archive_error);
      $('assistant-notice').textContent = actionNotice;
      $('assistant-notice').hidden = !actionNotice;
      $('assistant-error').textContent = error;
      $('assistant-error').hidden = !error;
      const recovery = state.startup_unread || {};
      const labels = {partial:'补收部分完成，已取得的消息已按编号核对', pulling:'正在查询历史', empty:'没有待补收消息', queued:'已按编号去重并入队', failed:'补收失败', cancelled:'已中断', first_start:'首次启动，无停机记录'};
      const phase = recovery.status || recovery.state;
      $('recovery-status').textContent = [labels[phase] || phase || '尚无补收记录',
        state.pending_windows ? '待核对窗口 ' + state.pending_windows + ' 个，可逐个重新补收' : '', recovery.window?.reconnect ? '连接中断' : '', recovery.count ? recovery.count + ' 条' : '', !recovery.window?.reconnect && recovery.window?.estimated ? '异常停机时间为估计值' : '', describe(recovery.error)].filter(Boolean).join('　·　');
      for (const gap of state.history_gaps || []) {
        $('recovery-status').textContent += '　·　尾号 ' + gap.accounts[0].slice(-4) + ' 历史覆盖不足，已保留供手动核对：' + date(gap.stopped_at) + ' 至 ' + date(gap.started_at);
      }
      if(state.retry_window){
        const w=state.retry_window;
        const who=w.accounts?.map(x=>'尾号 '+x.slice(-4)).join('、') || '已绑定账号';
        $('recovery-status').textContent += '　·　下次手动补收 ' + who + '，' + date(w.stopped_at) + ' 至 ' + date(w.started_at);
      }
      for (const control of actions) {
        const action = control.dataset.action;
        control.disabled = busy || (action === 'start' ? state.state !== 'not_started' :
          action === 'stop' ? state.state !== 'running' :
          action === 'think-handoff' ? state.state !== 'running' || !state.think_session_id || state.think_running || state.think_queue_depth > 0 :
          action === 'startup-unread' ? state.state !== 'running' || !state.startup_unread_retry_available || !!state.activity :
          state.state !== 'running' || !!state.activity || state.queue_depth > 0);
      }
      if (!promptLoaded) {
        $('startup-text').value = (await api(base + 'startup-prompt')).text;
        $('handoff-text').value = (await api(base + 'handoff-prompt')).text;
        $('save-handoff').disabled = false;
        promptLoaded = true;
        $('save-prompt').disabled = false;
      }
    } catch (error) {
      if (error.code === 'handler_unavailable' || error.code === 'module_not_found') {
        $('assistant-state').textContent = '未启动';
        $('assistant-session').textContent = '可在模块管理中启用助手插件。';
        $('assistant-think-session').textContent = '';
        $('assistant-work').textContent = '';
        $('assistant-error').hidden = true;
      } else {
        $('assistant-error').hidden = false;
        $('assistant-error').textContent = error.message;
      }
      actions.forEach(control => control.disabled = true);
      $('save-prompt').disabled = true;
      $('save-handoff').disabled = true;
      promptLoaded = false;
    } finally { refreshing = false; }
  }
  actions.forEach(control => control.onclick = async () => {
    if (busy) return;
    const body = {};
    if (control.dataset.action === 'handoff') {
      const note = window.prompt('给当前对话留言，指导本次换聊总结（选填）\n留空确认直接换聊，取消则不换聊。');
      if (note === null) return;
      if (note.trim()) body.note = note.trim();
    }
    busy = true;
    actionError = '';
    actionNotice = '';
    actions.forEach(item => item.disabled = true);
    try {
      await api(base + control.dataset.action, 'POST', body);
      actionNotice = doneNotes[control.dataset.action] || '操作已提交。';
    }
    catch (error) { actionError = error.message; }
    finally { busy = false; await refresh(); }
  });
  $('handoff-form').onsubmit = async event => {
    event.preventDefault();
    try {
      await api(base + 'handoff-prompt', 'PUT', {text: $('handoff-text').value});
      $('handoff-saved').textContent = '已保存，下次换聊使用。';
    } catch(error) { $('handoff-saved').textContent = error.message; }
  };
  $('startup-form').onsubmit = async event => {
    event.preventDefault();
    try {
      await api(base + 'startup-prompt', 'PUT', {text: $('startup-text').value});
      $('startup-saved').textContent = '已保存，下次补收使用。';
    } catch (error) { $('startup-saved').textContent = error.message; }
  };
  $('refresh-assistant').onclick = refresh;
  perform(async () => {
    if (!await sessionReady()) return;
    await refresh();
    setInterval(() => { if (!document.hidden) refresh(); }, 2000);
  });
})();
