'use strict';
let roots=[],rootId='',currentPath='',entries=[],chunkBytes=8*1024*1024,previewState=null;
let navigation=0,previewRequest=0,sortKey='name',sortDirection=1,dialogResolve=null,dialogAction=null,dialogBusy=false;
let uploadQueue=Promise.resolve(),nextOffset=null;
const selectedFiles=new Map();
let selectableFiles=[],pendingDelete=null,deleteBusy=false;
function size(bytes){return bytes<1024?bytes+' B':bytes<1048576?(bytes/1024).toFixed(1)+' KiB':bytes<1073741824?(bytes/1048576).toFixed(1)+' MiB':(bytes/1073741824).toFixed(1)+' GiB';}
function fileUrl(root,path,legacy=false){return legacy?((globalThis.XIXI_ADMIN_BASE||'')+'/v1/files/')+encodeURIComponent(path)+'/download':((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/download?root=')+encodeURIComponent(root)+'&path='+encodeURIComponent(path);}
function locationUrl(root,path){return ((globalThis.XIXI_ADMIN_BASE||'')+'/files?root=')+encodeURIComponent(root)+'&path='+encodeURIComponent(path);}
function writableDirectory(root=rootId,path=currentPath){const item=roots.find(r=>r.id===root);return !!item&&root!=='legacy'&&item.writable_prefixes.some(p=>p===''||path===p||path.startsWith(p+'/'));}
function closePreview(){++previewRequest;previewState=null;$('preview-box').hidden=true;$('file-preview').value='';renderEntries();}
function setControls(loading=false){const allowed=writableDirectory();$('file-upload').disabled=loading||!allowed;$('file-mkdir').disabled=loading||!allowed;$('file-up').disabled=loading||!currentPath;$('file-refresh').disabled=loading;$('file-refresh').textContent=loading?'读取中…':'刷新';$('drop-zone').classList.toggle('readonly',!allowed);document.querySelector('.drop-hint').textContent=allowed?'拖放文件上传到当前目录':'当前目录只读';$('file-rows').setAttribute('aria-busy',String(loading));$('file-more').disabled=loading;}
function renderRoots(){$('file-roots').replaceChildren();for(const root of roots){const e=button(root.name,()=>perform(()=>navigate(root.id,'')));e.className='secondary';e.classList.toggle('selected',root.id===rootId);e.title=root.display_path;e.setAttribute('aria-current',root.id===rootId?'location':'false');$('file-roots').append(e);}}
function directoryLink(title,root,path){const a=node('a',title);a.href=locationUrl(root,path);a.onclick=e=>{if(e.button||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;e.preventDefault();perform(()=>navigate(root,path));};return a;}
function renderLocation(){renderRoots();const root=roots.find(r=>r.id===rootId),parts=currentPath?currentPath.split('/'):[];$('file-path').value=root?.display_path==='/'?'/'+currentPath:(root?.display_path||rootId)+(currentPath?'/'+currentPath:'');$('breadcrumbs').replaceChildren(directoryLink(root?.name||rootId,rootId,''));for(let i=0;i<parts.length;i++){$('breadcrumbs').append(node('span','/'),directoryLink(parts[i],rootId,parts.slice(0,i+1).join('/')));}}
async function navigate(root,path,{history=true}={}){
 const sequence=++navigation;++previewRequest;setControls(true);
 try{const data=await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree?root=')+encodeURIComponent(root)+'&path='+encodeURIComponent(path));if(sequence!==navigation)return;
  rootId=root;currentPath=path;entries=data.items;selectedFiles.clear();nextOffset=data.next_offset??null;$('file-more').hidden=nextOffset===null;previewState=null;$('preview-box').hidden=true;$('file-preview').value='';$('file-filter').value='';renderLocation();renderEntries();
  if(history)window.history.pushState({root,path},'',locationUrl(root,path));notify('');
 }catch(error){if(sequence!==navigation)return;throw error;}finally{if(sequence===navigation)setControls();}
}
function renderEntries(){
 const query=$('file-filter').value.trim().toLocaleLowerCase();const visible=entries.filter(e=>e.name.toLocaleLowerCase().includes(query)).slice().sort((a,b)=>{
  if(a.type!==b.type)return a.type==='directory'?-1:1;
  const compare=sortKey==='name'?a.name.localeCompare(b.name,'zh-CN'):(a[sortKey]||0)-(b[sortKey]||0);return sortDirection*(compare||a.name.localeCompare(b.name,'zh-CN'));
 });$('file-rows').replaceChildren();$('file-count').textContent=visible.length+(query?' / '+entries.length:'')+' 项';$('file-empty').hidden=visible.length!==0;$('file-empty').textContent=query?'没有匹配的文件。':writableDirectory()?'这个目录还没有文件。可以上传或拖放文件到这里。':'这个目录还没有可显示的文件。';
 selectableFiles=rootId==='shared'?visible.filter(item=>item.writable&&item.revision&&!item.protected):[];
 for(const item of visible){const root=rootId,path=currentPath,row=node('tr'),name=node('td');if(item.protected){name.append(node('span','🔒 '+item.name,'protected-entry'));row.append(name,node('td','—'),node('td','—'),node('td','受保护','sub'));$('file-rows').append(row);continue;}const link=item.type==='directory'?directoryLink('📁 '+item.name,root,item.path):node('a','📄 '+item.name);link.className='entry-link'+(item.type==='directory'?' directory':'');
  if(root==='shared'&&item.writable&&item.revision){
   const check=node('input',undefined,'file-check');
   check.type='checkbox';
   check.checked=selectedFiles.has(item.name);
   check.setAttribute('aria-label','选择 '+item.name);
   check.onchange=()=>{
    if(check.checked)selectedFiles.set(item.name,item);
    else selectedFiles.delete(item.name);
    renderSelection();
   };
   name.append(check);
  }
  if(item.type==='file'){link.href=fileUrl(root,item.legacy_id||item.path,root==='legacy');link.onclick=event=>{if(event.button||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;event.preventDefault();perform(()=>preview(item,root));};}
  name.append(link);if(!item.writable)name.append(node('span','只读','read-badge'));row.append(name,node('td',item.type==='file'?size(item.size):'—','file-size'),node('td',date(item.modified)));
  const actions=node('td');if(item.type==='file'){const download=node('a','下载','button secondary small');download.href=fileUrl(root,item.legacy_id||item.path,root==='legacy');download.download=item.name;actions.append(download);}
  if(item.type==='directory'&&root!=='server'&&root!=='legacy'){
   const download=node('a','下载 ZIP','button secondary small');
   download.href=(globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/archive?'+new URLSearchParams({root,path:item.path});
   download.download=item.name+'.zip';
   actions.append(download);
  }
  if(item.writable)actions.append(button('改名',()=>askName('重命名',item.name,async name=>{if(name===item.name)return;await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/rename'),'POST',{root,path:item.path,new_name:name});if(root===rootId&&path===currentPath)await navigate(root,path,{history:false});notify('名称已修改。');})));
  row.append(actions);row.classList.toggle('previewing',previewState?.root===root&&previewState.path===item.path);$('file-rows').append(row);
 }
 renderSelection();
}
function renderSelection(){
 const count=selectedFiles.size;
 const all=$('file-select-all'),remove=$('file-delete');
 all.hidden=remove.hidden=rootId!=='shared';
 all.disabled=selectableFiles.length===0;
 all.checked=count>0&&count===selectableFiles.length;
 all.indeterminate=count>0&&!all.checked;
 remove.disabled=count===0||deleteBusy;
 remove.textContent=count?'删除所选（'+count+'）':'删除所选';
}
$('file-select-all').onchange=event=>{
 selectedFiles.clear();
 if(event.target.checked){
  for(const item of selectableFiles)selectedFiles.set(item.name,item);
 }
 for(const check of $('file-rows').querySelectorAll('input.file-check'))check.checked=event.target.checked;
 renderSelection();
};
$('file-delete').onclick=()=>{
 const items=[...selectedFiles.values()];
 if(rootId!=='shared'||!items.length)return;
 pendingDelete={root:rootId,path:currentPath,entries:items.map(({name,revision})=>({name,revision}))};
 $('delete-title').textContent='删除所选 '+items.length+' 项';
 $('delete-items').replaceChildren(...items.map(item=>node('li',(item.type==='directory'?'📁 ':'')+item.name)));
 $('delete-error').hidden=true;
 $('delete-dialog').showModal();
};
$('delete-cancel').onclick=()=>$('delete-dialog').close();
$('delete-dialog').addEventListener('cancel',event=>{if(deleteBusy)event.preventDefault();});
$('delete-form').onsubmit=async event=>{
 event.preventDefault();
 if(deleteBusy||!pendingDelete)return;
 const batch=pendingDelete;
 deleteBusy=true;
 $('delete-submit').disabled=$('delete-cancel').disabled=true;
 $('delete-error').hidden=true;
 try{
  const result=await api('/v1/file-tree/trash','POST',batch);
  $('delete-dialog').close();
  if(batch.root===rootId&&batch.path===currentPath){
   const moved=new Set(result.moved);
   entries=entries.filter(item=>!moved.has(item.name));
   selectedFiles.clear();
   try{await navigate(rootId,currentPath,{history:false});}
   catch(error){renderEntries();notify('删除操作已返回结果，刷新失败：'+error.message,true);return;}
  }
  const problems={entry_unavailable:'项目已移走或无法访问',directory_uploading:'文件夹中有未完成的上传',trash_move_failed:'无法移动到回收区',links_forbidden:'该项目是受保护的链接',file_changed:'项目已变化，请重新选择'};
  const details=result.failed.slice(0,3).map(({name,error})=>name+'（'+(problems[error]||'无法移动')+'）');
  const message='已移入回收区 '+result.moved.length+' 项。';
  notify(result.failed.length?message+' 失败 '+result.failed.length+' 项：'+details.join('、')+(result.failed.length>3?'等。':'。'):message,result.failed.length>0);
 }catch(error){
  $('delete-error').textContent=error.code==='trash_unavailable'?'回收区暂时无法使用。':error.message;
  $('delete-error').hidden=false;
 }finally{
  deleteBusy=false;
  $('delete-submit').disabled=$('delete-cancel').disabled=false;
  renderSelection();
 }
};
async function preview(item,root){
 const sequence=++previewRequest;const legacy=root==='legacy';notify('正在读取文件…');
 try{const data=await api(legacy?((globalThis.XIXI_ADMIN_BASE||'')+'/v1/files/')+encodeURIComponent(item.legacy_id)+'/preview':((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/content?root=')+encodeURIComponent(root)+'&path='+encodeURIComponent(item.path));if(sequence!==previewRequest||root!==rootId)return;
  previewState={root,path:item.path,sha:data.sha256,writable:!legacy&&item.writable};$('file-preview').value=legacy?data.content:data.text;$('file-preview').readOnly=!previewState.writable;$('save-file').disabled=!previewState.writable;$('preview-title').textContent=item.name;$('preview-meta').textContent=size(item.size)+' · '+date(item.modified)+(previewState.writable?' · 可另存副本':' · 只读');$('preview-download').href=fileUrl(root,item.legacy_id||item.path,legacy);$('preview-download').download=item.name;$('preview-box').hidden=false;renderEntries();notify('');
 }catch(error){if(sequence===previewRequest)throw error;}
}
function finishDialog(value){const done=dialogResolve;dialogResolve=null;dialogAction=null;$('name-dialog').close();done?.(value);}
function askName(title,value,action){if(dialogResolve)return Promise.resolve(null);$('name-title').textContent=title;$('name-value').value=value;$('name-error').textContent='';$('name-submit').disabled=false;$('name-cancel').disabled=false;dialogAction=action;$('name-dialog').showModal();$('name-value').focus();$('name-value').select();return new Promise(resolve=>{dialogResolve=resolve;});}
$('name-cancel').onclick=()=>{if(!dialogBusy)finishDialog(null);};
$('name-dialog').addEventListener('cancel',event=>{event.preventDefault();if(!dialogBusy)finishDialog(null);});
$('name-form').onsubmit=async event=>{event.preventDefault();if(dialogBusy||!dialogAction)return;const name=$('name-value').value.trim();if(!name)return;dialogBusy=true;$('name-submit').disabled=true;$('name-cancel').disabled=true;$('name-error').textContent='';try{await dialogAction(name);finishDialog(name);}catch(error){$('name-error').textContent=error.message;}finally{dialogBusy=false;$('name-submit').disabled=false;$('name-cancel').disabled=false;}};
$('file-up').onclick=()=>perform(()=>navigate(rootId,currentPath.split('/').slice(0,-1).join('/')));
$('file-refresh').onclick=()=>perform(()=>navigate(rootId,currentPath,{history:false}));
$('file-mkdir').onclick=()=>{const root=rootId,path=currentPath;askName('新建文件夹','',async name=>{await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/mkdir'),'POST',{root,path:path?path+'/'+name:name});if(root===rootId&&path===currentPath)await navigate(root,path,{history:false});notify('文件夹已创建。');});};
$('file-filter').oninput=()=>{selectedFiles.clear();renderEntries();};
for(const e of document.querySelectorAll('[data-sort]'))e.onclick=()=>{sortDirection=sortKey===e.dataset.sort?-sortDirection:1;sortKey=e.dataset.sort;renderEntries();};
$('path-form').onsubmit=event=>{event.preventDefault();const input=$('file-path').value.trim().replace(/\/+$/,'')||'/';const root=roots.filter(r=>r.id==='server'?input.startsWith('/'):input===r.display_path||input.startsWith(r.display_path+'/')).sort((a,b)=>b.display_path.length-a.display_path.length)[0];if(!root){notify('这个目录入口尚未接入。',true);return;}perform(()=>navigate(root.id,root.id==='server'?input.slice(1):input.slice(root.display_path.length).replace(/^\//,'')));};
$('close-preview').onclick=closePreview;
$('save-file').onclick=()=>{if(!previewState?.writable)return;const state={...previewState},content=$('file-preview').value;const source=state.path.split('/').pop();askName('另存文本副本',source.replace(/(\.[^.]*)?$/,'.copy$1'),async name=>{await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree/content'),'PUT',{root:state.root,path:state.path,content,expected_sha256:state.sha,new_name:name});if(rootId===state.root)await navigate(rootId,currentPath,{history:false});notify('副本已保存，原文件保留。');});};
async function uploadFile(file,root,path){
 const row=node('div',undefined,'upload-row'),name=node('strong',file.name),status=node('span','准备中'),cancel=button('取消',()=>{});row.append(name,status,cancel);$('upload-list').append(row);
 let id=null,cancelled=false,controller=new AbortController(),finished=false,cancelling=null;
 async function cancelOwned(){if(!id||finished)return;if(cancelling)return cancelling;cancelling=(async()=>{try{await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-uploads/')+encodeURIComponent(id),'DELETE',{});status.textContent='已取消';cancel.disabled=true;}catch(e){status.textContent='取消未确认：'+e.message;cancel.disabled=false;}})();await cancelling;cancelling=null;}
 cancel.onclick=()=>{cancelled=true;controller.abort();cancel.disabled=true;if(id)cancelOwned();else status.textContent='正在取消';};
 async function complete(){
  try{return await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-uploads/')+encodeURIComponent(id)+'/finish','POST',{});}
  catch(error){
   if(error.code==='upload_publication_conflict'||error.code==='already_exists'){status.textContent='目标已存在或被替换，未覆盖；请检查目录。';return null;}
   try{const state=await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-uploads/')+encodeURIComponent(id));if(state.status==='complete'&&state.receipt)return state.receipt;
    if(state.status==='publishing'||(state.status==='active'&&state.offset===state.total_size)){
     status.textContent='完成状态待确认；可安全重试完成';const retry=button('重试完成',()=>perform(async()=>{retry.disabled=true;try{const receipt=await complete();if(receipt){finished=true;status.textContent='完成 · SHA-256 '+receipt.sha256;cancel.disabled=true;retry.remove();if(root===rootId&&path===currentPath)await navigate(root,path,{history:false});}}finally{retry.disabled=false;}}));row.append(retry);return null;
    }status.textContent='上传状态：'+state.status+'，已接收 '+state.offset+' / '+state.total_size+' B';return null;
   }catch(checkError){status.textContent='完成状态未确认，请稍后检查上传记录。';return null;}
  }
 }
 try{
  const target=path?path+'/'+file.name:file.name;
  // Creation is not aborted: its response contains the owned ID needed to cancel.
  const start=await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-uploads'),'POST',{root,path:target,total_size:file.size});id=start.upload_id;
  if(cancelled){await cancelOwned();return;}
  for(let offset=0;offset<file.size;offset+=chunkBytes){await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-uploads/')+encodeURIComponent(id)+'/chunks?offset='+offset,'PUT',file.slice(offset,Math.min(file.size,offset+chunkBytes)),controller.signal);status.textContent=size(Math.min(file.size,offset+chunkBytes))+' / '+size(file.size);}
  if(cancelled){await cancelOwned();return;}status.textContent='校验并完成中';cancel.disabled=true;
  const receipt=await complete();if(receipt){finished=true;status.textContent='完成 · SHA-256 '+receipt.sha256;if(root===rootId&&path===currentPath)await navigate(root,path,{history:false});}
 }catch(error){if(cancelled)await cancelOwned();else{status.textContent='上传失败：'+error.message;cancel.disabled=!id;}}
}
function uploadFiles(files){if(!writableDirectory()){notify('当前目录只读。',true);return;}const root=rootId,path=currentPath;for(const file of files)uploadQueue=uploadQueue.then(()=>uploadFile(file,root,path)).catch(()=>notify('上传没有完成，请检查上传记录。',true));}
$('file-upload').onclick=()=>$('file-input').click();
$('file-input').onchange=event=>{uploadFiles(event.target.files);event.target.value='';};
for(const name of ['dragenter','dragover'])$('drop-zone').addEventListener(name,event=>{event.preventDefault();if(writableDirectory())$('drop-zone').classList.add('dragging');});
$('drop-zone').addEventListener('dragleave',()=>$('drop-zone').classList.remove('dragging'));
$('drop-zone').addEventListener('drop',event=>{event.preventDefault();$('drop-zone').classList.remove('dragging');uploadFiles(event.dataTransfer.files);});
window.addEventListener('popstate',()=>{const params=new URLSearchParams(location.search);const root=params.get('root')||roots[0]?.id;if(roots.some(r=>r.id===root))perform(()=>navigate(root,params.get('path')||'',{history:false}));});
async function start(){if(!await sessionReady())return;const data=await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-roots'));roots=data.roots;chunkBytes=data.chunk_bytes;const params=new URLSearchParams(location.search);const root=roots.some(r=>r.id===params.get('root'))?params.get('root'):data.default_root;rootId=root;renderRoots();await navigate(root,params.get('path')||'',{history:false});window.history.replaceState({root:rootId,path:currentPath},'',locationUrl(rootId,currentPath));}
start().catch(error=>notify(error.message,true));

$('file-more').onclick=()=>perform(async()=>{if(nextOffset===null)return;const root=rootId,path=currentPath,sequence=navigation,offset=nextOffset;$('file-more').disabled=true;try{const data=await api(((globalThis.XIXI_ADMIN_BASE||'')+'/v1/file-tree?root=')+encodeURIComponent(root)+'&path='+encodeURIComponent(path)+'&offset='+offset);if(sequence!==navigation)return;const loaded=new Map(entries.map(item=>[item.path,item]));for(const item of data.items)loaded.set(item.path,item);entries=[...loaded.values()];nextOffset=data.next_offset??null;$('file-more').hidden=nextOffset===null;renderEntries();}finally{$('file-more').disabled=false;}});
