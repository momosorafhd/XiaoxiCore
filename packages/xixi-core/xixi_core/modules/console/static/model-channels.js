'use strict';
(() => {
  const url = '/api/model-catalog';
  const types = {openai_chat_completion:'OpenAI 兼容聊天接口',openai_responses:'OpenAI Responses',openrouter_chat_completion:'OpenRouter'};
  const discovered = new Map(), tested = new Map();
  let catalog, sourceId = '', editing = '', pendingAction, page = 0, busy = false;
  const pageSize = 20;
  const source = () => catalog.sources.find(item => item.id === sourceId);
  const post = (action, data) => api(url+'/'+action,'POST',data);
  const mutate = (action, data) => post(action,{...data,revision:catalog.revision});
  const tell = message => { $('catalog-status').textContent = message; };

  async function work(action, target = $('catalog-status')) {
    if (busy) return;
    busy = true;
    const dialog = document.querySelector('.catalog-dialog[open]');
    $('catalog').inert = true;
    if (dialog) dialog.setAttribute('aria-busy','true');
    if (dialog) for (const control of dialog.querySelectorAll('button')) control.disabled = true;
    target.textContent = '处理中…';
    try { await action(); }
    catch (error) {target.textContent = error.message;}
    finally {
      busy = false;
      $('catalog').inert = !catalog;
      if (dialog) {
        dialog.removeAttribute('aria-busy');
        for (const control of dialog.querySelectorAll('button')) control.disabled = false;
      }
    }
  }
  function showTab(config) {
    $('source-config').hidden = !config;
    $('model-view').hidden = config;
    $('models-tab').setAttribute('aria-pressed',String(!config));
    $('config-tab').setAttribute('aria-pressed',String(config));
  }
  function renderSources() {
    const nodes = catalog.sources.map(s => {
      const count = catalog.models.filter(model => model.source === s.id).length;
      const choice = button('',() => choose(s.id));
      choice.setAttribute('aria-pressed',String(s.id === sourceId));
      choice.append(node('strong',s.id),node('small',types[s.type]+' · '+count+' 个绑定'));
      return choice;
    });
    $('source-list').replaceChildren(...nodes);
    if (!nodes.length) $('source-list').append(node('p','暂无渠道','muted'));
  }
  function choose(id) {
    sourceId = id;
    const s = source();
    $('source-title').textContent = s ? s.id : '新增渠道';
    $('source-info').textContent = s ? types[s.type]+' · '+(s.configured ? '密钥已配置' : '待配置密钥') : '';
    $('source-tabs').hidden = !s;
    $('remove-source').hidden = !s;
    $('channel-name').value = id; $('channel-name').readOnly = !!s;
    $('channel-base').value = s?.base || ''; $('channel-kind').value = s?.type || 'openai_chat_completion';
    $('channel-key').value = $('channel-proxy').value = '';
    $('channel-key').required = !s?.configured;
    $('clear-proxy').checked = false;
    $('key-note').textContent = s?.configured ? '留空沿用已有密钥，更换地址时请重新填写。' : '';
    $('credential-location').hidden = !s?.credentialRef;
    $('credential-ref').textContent = s?.credentialRef || '';
    $('proxy-note').textContent = s?.uses_proxy ? '已配置代理，留空沿用。' : '当前为直连。';
    $('model-search').value = ''; $('model-filter').value = 'all'; page = 0;
    renderSources(); showTab(!s); renderModels(); tell('');
  }
  function modelRow(binding, upstream) {
    const li = node('li',undefined,'model-row'), main = node('div'), actions = node('div',undefined,'model-actions');
    const title = binding?.id || upstream.id;
    const details = [];
    if (binding) {
      details.push(binding.model, binding.enabled ? '已启用' : '已停用');
      if (catalog.default === binding.id) details.push('默认模型');
    } else if (upstream.name && upstream.name !== upstream.id) details.push(upstream.name);
    if (upstream?.context_length) details.push('上下文 '+upstream.context_length.toLocaleString());
    if (binding ? binding.modalities?.includes('image') : upstream.image) details.push('图像输入');
    if (binding && tested.has(binding.id)) details.push(tested.get(binding.id));
    main.append(node('strong',title));
    if (details.length) main.append(node('span',details.join(' · '),'model-description'));
    if (binding) {
      const test = button('测试',() => confirmAction('测试模型','向 '+title+' 发送一次简短的模型请求，渠道可能计费。','开始测试', async () => {
        const response = await post('test',{id:title});
        tested.set(title,'测试通过 · '+response.latency_ms+' ms'); renderModels();
        return '测试通过，耗时 '+response.latency_ms+' ms。';
      }));
      test.disabled = !binding.enabled;
      const toggle = button(binding.enabled ? '停用':'启用',() => work(async () => {
        catalog = await mutate('toggle',{source:sourceId,id:title,enabled:!binding.enabled});
        tested.delete(title); renderModels(); tell(binding.enabled ? '绑定已停用。' : '绑定已启用。');
      }));
      actions.append(test,button('编辑',() => editBinding(binding,upstream)),toggle,
        button('删除',() => confirmAction('删除模型绑定','将移除绑定「'+title+'」。引用此名称的插件将无法继续使用它。'+(catalog.default === title ? '若这是最后一个可用绑定，默认模型也会清空。' : ''),'删除绑定', async () => {
          catalog = await mutate('delete-binding',{source:sourceId,id:title});
          tested.delete(title); renderSources(); renderModels(); return '绑定已删除。';
        },true)));
    } else actions.append(button('＋ 添加',() => editBinding(null,upstream)));
    li.append(main,actions);
    return li;
  }
  function renderModels() {
    const bindings = catalog.models.filter(m => m.source === sourceId);
    const upstream = discovered.get(sourceId);
    const lookup = new Map((upstream || []).map(m => [m.id,m]));
    const configured = new Set(bindings.map(m => m.model));
    const filter = $('model-filter').value, query = $('model-search').value.trim().toLowerCase();
    const rows = [];
    if (filter !== 'available') for (const b of bindings) rows.push([b,lookup.get(b.model)]);
    if (filter !== 'bound') for (const m of lookup.values()) if (!configured.has(m.id)) rows.push([null,m]);
    const matched = rows.filter(([b,m]) => [b?.id,b?.model,m?.id,m?.name].some(v => v?.toLowerCase().includes(query)));
    const pages = Math.max(1,Math.ceil(matched.length/pageSize));
    page = Math.min(page,pages-1);
    $('model-rows').replaceChildren(...matched.slice(page*pageSize,(page+1)*pageSize).map(([b,m]) => modelRow(b,m)));
    let summary = '已绑定 '+bindings.length+' 个模型';
    if (upstream) summary += ' · 渠道返回 '+upstream.length+' 个模型';
    if (!matched.length) summary += !upstream && !query && filter !== 'bound' ? '。可获取模型列表或手动添加。' : ' · 没有匹配项';
    $('list-count').textContent = summary;
    $('model-pages').hidden = pages <= 1;
    $('page-count').textContent = (page+1)+' / '+pages;
    $('models-prev').disabled = !page; $('models-next').disabled = page >= pages-1;
  }
  function editBinding(binding, upstream) {
    editing = binding?.id || '';
    $('binding-title').textContent = binding ? '编辑模型绑定' : (upstream ? '添加模型绑定' : '自定义模型');
    let name = upstream?.id || '';
    if (catalog.models.some(m => m.id === name)) name = sourceId+'/'+name;
    $('binding-name').value = binding?.id || name;
    $('binding-name').readOnly = !!binding;
    $('binding-source').replaceChildren(...catalog.sources.map(s => new Option(s.id,s.id)));
    $('binding-source').value = binding?.source || sourceId;
    $('binding-model').value = binding?.model || upstream?.id || '';
    $('binding-image').checked = binding ? !!binding.modalities?.includes('image') : !!upstream?.image;
    $('binding-default').checked = !!binding && catalog.default === binding.id;
    $('binding-default').disabled = !!binding && (!binding.enabled || catalog.default === binding.id);
    $('binding-status').textContent = ''; $('binding-dialog').showModal();
  }
  function confirmAction(title, description, label, action, danger=false) {
    pendingAction = action;
    $('confirm-title').textContent = title; $('confirm-text').textContent = description;
    $('confirm-action').textContent = label; $('confirm-action').className = danger ? 'danger' : 'primary';
    $('confirm-status').textContent = ''; $('catalog-confirm').showModal();
  }
  async function fetchModels() {
    const data = await post('discover',{source:sourceId});
    discovered.set(sourceId,data.models); page = 0; renderModels(); showTab(false);
    tell('已获取 '+data.models.length+' 个模型。');
  }
  $('new-source').onclick = () => {choose(''); $('channel-name').focus();};
  $('config-tab').onclick = () => showTab(true); $('models-tab').onclick = () => showTab(false);
  $('discover').onclick = () => work(fetchModels);
  $('custom-model').onclick = () => editBinding(null,null);
  $('model-search').oninput = $('model-filter').onchange = () => {page = 0; renderModels();};
  $('models-prev').onclick = () => {page--; renderModels();}; $('models-next').onclick = () => {page++; renderModels();};
  $('cancel-binding').onclick = () => $('binding-dialog').close();
  $('cancel-action').onclick = () => $('catalog-confirm').close();
  for (const d of document.querySelectorAll('.catalog-dialog')) d.addEventListener('cancel',e => {if (busy)e.preventDefault();});
  $('confirm-action').onclick = () => work(async () => {
    const message = await pendingAction();
    $('catalog-confirm').close(); tell(message);
  },$('confirm-status'));
  $('remove-source').onclick = () => confirmAction('删除渠道','删除「'+sourceId+'」及其保存的密钥。该渠道须先移除全部绑定。','删除渠道',async () => {
    catalog = await mutate('delete-source',{source:sourceId}); discovered.delete(sourceId);
    choose(catalog.sources[0]?.id || ''); return '渠道已删除。';
  },true);
  $('source-config').onsubmit = e => {
    e.preventDefault(); const fetchAfter = e.submitter?.value === 'discover';
    work(async () => {
      const id = $('channel-name').value.trim();
      catalog = await mutate('source',{source:id,create:!sourceId,base:$('channel-base').value.trim(),type:$('channel-kind').value,
        key:$('channel-key').value,proxy:$('channel-proxy').value.trim(),clear_proxy:$('clear-proxy').checked});
      discovered.delete(id); choose(id);
      if (fetchAfter) {
        try {await fetchModels();} catch (error) {tell('渠道已保存。'+error.message);}
      } else {showTab(true); tell('渠道已保存。');}
    });
  };
  $('binding-form').onsubmit = e => {
    e.preventDefault();
    work(async () => {
      const id = $('binding-name').value.trim(), destination = $('binding-source').value;
      catalog = await mutate('binding',{id,source:destination,model:$('binding-model').value.trim(),create:!editing,
        image:$('binding-image').checked,default:$('binding-default').checked});
      tested.delete(id); $('binding-dialog').close(); choose(destination); tell('绑定「'+id+'」已保存。');
    },$('binding-status'));
  };
  window.addEventListener('pagehide',() => {$('channel-key').value = '';});
  work(async () => {catalog = await api(url); choose(catalog.sources[0]?.id || '');});
})();
