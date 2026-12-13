'use strict';
const trashApi = '/v1/file-tree/trash';
let batch = '', folder = '', selected = new Map(), loading = 0, deleting = false, previewSequence = 0;
let visible = [];
function itemKey(item) {return JSON.stringify([item.batch,item.name]);}
function updatePurge() {
  const all = $('trash-all');
  all.checked = !!visible.length && selected.size === visible.length;
  all.indeterminate = selected.size > 0 && !all.checked;
  all.disabled = deleting || !visible.length;
  $('trash-all-label').hidden = $('trash-count').hidden = !!batch;
  $('trash-count').textContent = '已选 '+selected.size+' / '+visible.length+' 项';
  $('trash-purge').disabled = deleting || !selected.size;
}
$('trash-all').onchange = event => {
  const checked = event.target.checked;
  selected.clear();
  if (checked) for (const item of visible) selected.set(itemKey(item),item);
  for (const input of $('trash-items').querySelectorAll('input[type="checkbox"]')) input.checked = checked;
  updatePurge();
};
function trashQuery(item) {return '?' + new URLSearchParams({batch: item.batch, path: item.path});}
async function showFile(item) {
  const seq = ++previewSequence;
  $('preview-name').textContent = item.name;
  $('preview-text').textContent = '正在读取…';
  $('trash-download').href = (globalThis.XIXI_ADMIN_BASE || '')+trashApi+'-download'+trashQuery(item);
  $('trash-preview').showModal();
  try {
    const result = await api(trashApi+'-preview'+trashQuery(item));
    if (seq === previewSequence) $('preview-text').textContent = result.text;
  } catch (e) {if (seq === previewSequence) $('preview-text').textContent = e.message;}
}
function entryRow(item) {
  const row = node('tr'), check = node('td'), name = node('td');
  if (!batch) {
    const input = node('input'); input.type = 'checkbox'; input.setAttribute('aria-label', '选择 '+item.original);
    input.onchange = () => {
      const key = itemKey(item);
      if (input.checked) selected.set(key,item); else selected.delete(key);
      updatePurge();
    };
    check.append(input);
  }
  const isDir = item.type === 'directory';
  name.append(button((isDir ? '📁 ' : '')+item.name, () => isDir ? browse(item.batch,item.path) : showFile(item)));
  row.append(check,name,node('td',item.original),node('td',date(item.deleted_at)),node('td',isDir ? '—' : item.size+' B'));
  return row;
}
async function browse(nextBatch = batch, nextFolder = folder, message = '') {
  const seq = ++loading;
  visible = []; selected.clear(); updatePurge();
  $('trash-items').replaceChildren();
  $('trash-status').textContent = '正在读取…';
  try {
    const data = await api(trashApi+(nextBatch ? trashQuery({batch:nextBatch,path:nextFolder}) : ''));
    if (seq !== loading) return;
    batch = nextBatch; folder = nextFolder;
    visible = batch ? [] : data.items; updatePurge();
    $('trash-location').textContent = folder ? '回收区 / '+folder : '全部已移入回收区的项目';
    $('trash-up').hidden = !batch;
    $('trash-purge').hidden = !!batch;
    $('trash-items').replaceChildren(...data.items.map(entryRow));
    $('trash-status').textContent = [message, data.unavailable ? '有 '+data.unavailable+' 个批次暂时无法读取。' : '', data.items.length ? '' : (batch ? '此文件夹为空。' : '回收区为空。')].filter(Boolean).join(' ');
  } catch (e) {if (seq === loading) $('trash-status').textContent = e.message;}
}
$('trash-up').onclick = () => {const parent = folder.split('/').slice(0,-1).join('/'); browse(parent ? batch : '',parent);};
$('trash-refresh').onclick = () => browse();
$('preview-close').onclick = () => $('trash-preview').close();
$('trash-purge').onclick = () => {
  $('purge-title').textContent = '永久删除所选 '+selected.size+' 项？';
  $('purge-progress').textContent = '';
  $('purge-names').replaceChildren(...Array.from(selected.values(), v => node('li',v.original)));
  $('purge-confirm').showModal();
};
$('purge-cancel').onclick = () => $('purge-confirm').close();
$('purge-confirm').addEventListener('cancel', e => {if(deleting)e.preventDefault();});
$('purge-submit').onclick = async () => {
  if (deleting || !selected.size) return;
  deleting = true;
  $('purge-submit').disabled = $('purge-cancel').disabled = true;
  const entries = Array.from(selected.values(), ({batch,name,revision}) => ({batch,name,revision}));
  let deleted = 0, processed = 0;
  const failed = [];
  try {
    // The worker validates at most 200 names and revisions per request.
    while (processed < entries.length) {
      $('purge-progress').textContent = '已处理 '+processed+' / '+entries.length+' 项…';
      const chunk = entries.slice(processed,processed+200);
      const result = await api(trashApi+'-purge','POST',{entries:chunk});
      deleted += result.deleted.length;
      failed.push(...result.failed.map(item => item.name));
      processed += chunk.length;
    }
    await browse('','','已永久删除 '+deleted+' 项。'+(failed.length ? '未删除：'+failed.join('、') : ''));
  } catch (e) {
    await browse('','','已确认删除 '+deleted+' 项，后续批次已停止。'+e.message+' 请核对刷新后的列表。');
  }
  finally {
    deleting = false; $('purge-submit').disabled = $('purge-cancel').disabled = false;
    $('purge-confirm').close(); updatePurge();
  }
};
browse();
