import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {ExistingDshBridge} from '../src/existing-dsh.mjs';
import {definitions} from '../src/tool-definitions.mjs';
import {createBridgeServer} from '../src/server.mjs';
import {inject as hostInject,loadNativePromptRenderCapabilities} from '../src/existing-dsh-plugin.mjs';
import {readFileSync} from 'node:fs';
import {createUserMessage} from '@deepseek-ai/dsh-llm';

function fakeHost(){
  const agents=new Map(),listeners=new Set(),createdListeners=new Set(),history=new Map(),otherListeners=new Map();
  const calls={createdRequests:[],create:0,prompt:0,selectGlobal:0,resume:[],callbacks:[],failAdmission:false,toolsByAgent:new Map(),unrelatedToolUntouched:true};
  const emit=(agent,type,data)=>{const event={type,data,seq:agent.session.seq++,time:Date.now()};history.get(agent.id).push({type:'event',event});for(const listener of listeners)listener(agent.session,event);};
  const ctx={
    on(name,listener){if(name==='session/event')listeners.add(listener);else if(name==='agent/created')createdListeners.add(listener);else {const entries=otherListeners.get(name)??new Set();entries.add(listener);otherListeners.set(name,entries);}return ()=>{listeners.delete(listener);createdListeners.delete(listener);otherListeners.get(name)?.delete(listener);};},
    bail(name,payload){for(const listener of otherListeners.get(name)??[]){const result=listener(payload);if(result!==undefined)return result;}},
    agents:{get:id=>agents.get(id)},sessions:{async flush(){}},
    agentDefaultModel:{currentSelection(){return {provider:'native-provider',model:'native-default'};}},
    agentPresets:{async list(){return [{id:'standard'},{id:'minimal'},{id:'ptc',broken:'SYNTHETIC_SECRET'}];},composedPreset(ctx){return ctx._preset;}},
    llm:{async resolveCallConfig(c){return c;},async resolveModelInfo(){return {contextWindow:8192};}},
    tools:{},systemPrompt:{},tokenMeter:{measure(){return {totalTokens:256};}},
    sessionController:{
      async create(request){const {sessionId}=request;calls.createdRequests.push({...request});calls.create++;history.set(sessionId,[]);let current={provider:'native-provider',model:'native-default'};
        const tools=new Map();calls.toolsByAgent.set(sessionId,tools);
        const agent={id:sessionId,session:{id:sessionId,seq:0,header:{agentPreset:request.agentPreset??'minimal'},
          snapshotEvents:()=>history.get(sessionId).map(row=>row.event)},options:{},status:'idle',inbox:{nextTurn:[],nextStep:[]},
          model:{current:()=>current,select:v=>{current=v;}},
          ctx:{_preset:request.agentPreset??'minimal',on(){return ()=>{};},systemPrompt:{section(v){agent.system=v;return ()=>{};},suppressRuntimeContext(){agent.runtimeContextSuppressed=true;return ()=>{};}},tools:{view(){return {restrictableNames:new Set(request.agentPreset==='minimal'?['bash','send_message']:['bash','web_search','send_message'])};},restrict(v){agent.restriction=v;return ()=>{};},register(v){tools.set(v.name,v);return ()=>tools.delete(v.name);}}},
          cancel(_cause,options){agent.cancelOptions=options;agent.status='idle';emit(agent,'turn/end',{turn:1,reason:{kind:'aborted'}});},
          inject(message){agent.inbox.nextStep.push(message);emit(agent,'agent/inbox/spliced',{target:'next-step',inserted:[message]});},
          steer(message){agent.inject(message);},
          async whenIdle(){}
        };agents.set(sessionId,agent);for(const f of createdListeners)await f({agent});return {sessionId};},
      async resolveAgent(id){calls.resume.push(id);const agent=agents.get(id);return agent?{agent}:{error:Error('NOT_FOUND')};},
      async prompt(r){calls.prompt++;if(calls.failAdmission)throw Error('transport lost');const a=agents.get(r.sessionId);a.status='running';
        emit(a,'agent/inbox/spliced',{target:'next-turn',start:0,inserted:[{source:{rpcId:r.requestId}}]});
        emit(a,'user/message',{source:{rpcId:r.requestId},content:r.content});return {accepted:true};},
      async selectModel(){calls.selectGlobal++;throw Error('global default must not change');},
      async state({sessionId}){const a=agents.get(sessionId);if(!a)throw Error('NOT_FOUND');return {running:a.status==='running',queue:[],pendingInput:[]};},
      async events({address,beforeSeq}){const records=history.get(address.sessionId)??[];return {records:records.filter(r=>beforeSeq===undefined||r.event.seq<beforeSeq),hasMore:false};},
      async modelCatalog(){return {default:{provider:'native-provider',model:'native-default'},routableProviders:['native-provider'],groups:[{id:'native-provider',name:'Native',apiKey:'SYNTHETIC_SECRET',models:[{id:'native-default',name:'Default'}]}],failures:[]};},
    }
  };
  return {ctx,calls,agents,history,emit,finish(id,text='answer',reason={kind:'completed'}){const a=agents.get(id);emit(a,'assistant/message',{content:[{type:'text',text}]});a.status='idle';emit(a,'turn/end',{turn:1,reason});}};
}
async function fixture(t,options={}){
  const root=await mkdtemp(join(tmpdir(),'xixi-existing-'));const host=fakeHost();
  const b=await ExistingDshBridge.open(host.ctx,{root,defineTool:v=>v,createUserMessage,acquireLease:async root=>({root,release:async()=>{}}),callback:async body=>{host.calls.callbacks.push(body);return {ok:true,data:{status:'accepted'}};},...options});
  t.after(async()=>{if(!b.closing)await b.close();await rm(root,{recursive:true,force:true,maxRetries:3});});return {b,root,...host};
}
const config=(id='daily')=>({id,kind:'daily',model:'chosen-model',libraryMode:'external',toolScopes:['send_message','task_create','library_search'],promptSections:[{id:'role',placement:'system',version:1,text:'role literal {{x}}'},{id:'start',placement:'start',version:1,text:'initial summary'}]});
const tick=()=>new Promise(resolve=>setTimeout(resolve,10));

test('three platform kinds resolve catalog effort and scope dialogue and wakeup tools',async t=>{
  const {b,ctx,agents,calls}=await fixture(t,{dailyNativeTools:['web_search']});
  ctx.llm.resolveModelInfo=async()=>({reasoning:{efforts:[{id:'off'},{id:'low'},{id:'high'},{id:'max'}]}});
  const platformLibraryTools=true,toolScopes=[];
  const daily=await b.session({id:'live-daily',kind:'daily',preferredReasoningEffort:'low',platformLibraryTools,toolScopes});
  const think=await b.session({id:'live-think',kind:'think',preferredReasoningEffort:'high',platformLibraryTools,toolScopes});
  const work=await b.session({id:'live-work',kind:'work',preferredReasoningEffort:'medium',platformLibraryTools,toolScopes});
  assert.deepEqual(agents.get(daily.remoteSessionId).restriction,{allow:['web_search']});
  const minimal=await b.session({id:'live-minimal',kind:'daily',agentPreset:'minimal',platformLibraryTools,toolScopes});
  assert.deepEqual(agents.get(minimal.remoteSessionId).restriction,{allow:[]});
  assert.deepEqual(agents.get(think.remoteSessionId).restriction,{deny:['send_message']});
  assert.equal(agents.get(work.remoteSessionId).model.current().reasoningEffort,'high');
  assert.equal(agents.get(daily.remoteSessionId).model.current().reasoningEffort,'low');
  const origin={channel:'fixture',peer:'owner'};
  await b.deliver(think.id,{inputId:'think-input',text:'question',assistantTools:['message_daily','send_message','task_cancel','task_create','wakeup_schedule'],assistantOrigin:origin});
  assert.ok(calls.toolsByAgent.get(think.remoteSessionId).has('task_cancel'));
  assert.ok(calls.toolsByAgent.get(think.remoteSessionId).has('send_message'));
  assert.ok(calls.toolsByAgent.get(think.remoteSessionId).has('wakeup_schedule'));
  assert.equal((await b.dialogue(think.id)).items[0].text,'question');
  await assert.rejects(b.deliver(daily.id,{inputId:'daily-input',text:'new',assistantTools:['task_cancel']}),
    /INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await assert.rejects(b.deliver(work.id,{inputId:'invalid-wakeup',text:'new',assistantTools:['wakeup_schedule']}),
    /INVALID_PLATFORM_ASSISTANT_TOOLS/);
});

test('owner steering joins the running daily input without cancellation or another prompt',async t=>{
  const {b,ctx,agents,calls,finish,emit}=await fixture(t);
  const daily=await b.session({id:'steer-daily',kind:'daily',platformLibraryTools:true,toolScopes:[]});
  const agent=agents.get(daily.remoteSessionId);
  const assistantOrigin={channel:'fixture',peer:'owner'};
  const input={inputId:'supplement',parentInputId:'daily-input',text:'follow this detail',assistantOrigin};
  assert.equal((await b.steer(daily.id,input)).status,'deferred');
  await b.deliver(daily.id,{inputId:'daily-input',text:'original',assistantTools:['send_message'],assistantOrigin});
  const imageStarted=Promise.withResolvers(),imageSaved=Promise.withResolvers();
  ctx.attachments={saveImages(){imageStarted.resolve();return imageSaved.promise;}};
  const steering=b.steer(daily.id,{...input,images:[{data:'YWJj',mimeType:'image/png'}]});
  await imageStarted.promise;
  assert.equal(agent.status,'running');
  imageSaved.resolve([{id:'steer-image'}]);
  assert.equal((await steering).status,'accepted');
  assert.equal(b.steerStatus(daily.id,input.inputId).status,'accepted');
  assert.equal((await b.steer(daily.id,{...input,images:[{data:'YWJj',mimeType:'image/png'}]})).status,'accepted');
  assert.equal(agent.inbox.nextStep.length,1);
  const admitted=agent.inbox.nextStep.shift();
  assert.equal(admitted.content[0].text,input.text);
  assert.equal(admitted.content[1].attachment.id,'steer-image');
  emit(agent,'user/message',admitted);
  await assert.rejects(b.steer(daily.id,{...input,inputId:'other-owner',assistantOrigin:{...assistantOrigin,peer:'other'}}),
    /STEERING_ORIGIN_MISMATCH/);
  assert.equal(calls.prompt,1);
  assert.equal(agent.cancelOptions,undefined);
  const lateImageStarted=Promise.withResolvers(),lateImageSaved=Promise.withResolvers();
  ctx.attachments={saveImages(){lateImageStarted.resolve();return lateImageSaved.promise;}};
  const late=b.steer(daily.id,{...input,inputId:'late-image',images:[{data:'YWJj',mimeType:'image/png'}]});
  await lateImageStarted.promise;
  finish(daily.remoteSessionId);
  lateImageSaved.resolve([{id:'too-late'}]);
  assert.equal((await late).status,'deferred');
  assert.equal((await b.waitInput(daily.id,'daily-input')).status,'completed');
  assert.equal((await b.steer(daily.id,{...input,inputId:'too-late'})).status,'deferred');
});

test('daily abort fences a not-yet-admitted input and an overdue work notice does not start a turn',async t=>{
  const {b,ctx,agents,calls,finish}=await fixture(t);
  const daily=await b.session({id:'early-daily',kind:'daily',platformLibraryTools:true,toolScopes:[]});
  const work=await b.session({id:'notice-work',kind:'work',platformLibraryTools:true,toolScopes:[]});
  await b.cancel(daily.id,{inputId:'old-daily',keepInbox:false});
  assert.equal((await b.deliver(daily.id,{inputId:'old-daily',text:'old'})).status,'stopped');
  assert.equal(calls.prompt,0);
  const imageStarted=Promise.withResolvers(),imageSaved=Promise.withResolvers();
  ctx.attachments={saveImages(){imageStarted.resolve();return imageSaved.promise;}};
  const preparing=b.deliver(daily.id,{inputId:'with-image',text:'old image',images:[{data:'YWJj',mimeType:'image/png'}]});
  await imageStarted.promise;
  const abort=b.cancel(daily.id,{inputId:'with-image',keepInbox:false});
  imageSaved.resolve([{id:'fixture-image'}]);
  assert.equal((await preparing).status,'stopped');
  assert.equal((await abort).beforeSubmission,true);
  assert.equal(calls.prompt,0);
  await b.deliver(work.id,{inputId:'work-input',text:'work'});
  await b.deliver(daily.id,{inputId:'new-daily',text:'new'});
  const notice={inputId:'work-input',noticeId:'first-overdue',text:'检查当前进度'};
  assert.equal((await b.remindWork(work.id,notice)).status,'accepted');
  assert.equal((await b.remindWork(work.id,notice)).status,'accepted');
  assert.equal(agents.get(work.remoteSessionId).inbox.nextStep.length,1);
  assert.match(agents.get(work.remoteSessionId).inbox.nextStep[0].content[0].text,/Core 工作超期提醒/);
  assert.equal(calls.prompt,2);
  finish(work.remoteSessionId);
  await b.waitInput(work.id,'work-input');
  assert.equal((await b.remindWork(work.id,{...notice,noticeId:'late'})).status,'finished');
});

test('loading plugin does not enumerate or resume any existing DSH session',async t=>{const f=await fixture(t);assert.equal(f.calls.create,0);assert.deepEqual(f.calls.resume,[]);assert.equal((await f.b.health()).connectionMode,'existing-dsh');assert.equal((await f.b.health()).onlineVerified,false);});
test('creates dedicated stable host session and changes only its local model',async t=>{const f=await fixture(t);const a=await f.b.session(config());await f.b.session(config());assert.equal(f.calls.create,1);assert.equal(f.calls.selectGlobal,0);assert.match(a.remoteSessionId,/^xixi-/);const agent=f.agents.get(a.remoteSessionId);assert.equal(agent.model.current().model,'chosen-model');assert.deepEqual(agent.restriction,{allow:[]});assert.equal(agent.system.complete,true);assert.match(agent.system.text,/role literal/);assert.deepEqual([...f.calls.toolsByAgent.get(agent.id).keys()],['send_message','task_create','library_search']);});
test('Core pins standard even when host new-task default changes and provider is explicit per purpose',async t=>{
 const f=await fixture(t),c={...config('other-provider'),modelOptions:{provider:'other-provider',reasoningEffort:'high'}};
 const created=await f.b.session(c),agent=f.agents.get(created.remoteSessionId);
 assert.equal(f.calls.createdRequests[0].agentPreset,'standard');
 assert.deepEqual(agent.model.current(),{provider:'other-provider',model:'chosen-model',reasoningEffort:'high'});
 assert.equal(f.calls.selectGlobal,0);
});
test('different Core installations do not reuse the same host session id',async t=>{const a=await fixture(t),b=await fixture(t);assert.notEqual((await a.b.session(config())).remoteSessionId,(await b.b.session(config())).remoteSessionId);});
test('session id cannot grant access to arbitrary DSH session',async t=>{const f=await fixture(t);await assert.rejects(f.b.state('human-session'),/OWNED/);await assert.rejects(f.b.getAgent('human-session'),/OWNED/);assert.deepEqual(f.calls.resume,[]);});
test('accepted is separate from turn completion and repeated input is not replayed',async t=>{const f=await fixture(t);const s=await f.b.session(config());const input={inputId:'msg1',text:'hello'};assert.equal((await f.b.deliver('daily',input)).status,'running');assert.equal((await f.b.input('daily','msg1')).status,'running');await f.b.deliver('daily',input);assert.equal(f.calls.prompt,1);f.finish(s.remoteSessionId);await tick();const result=await f.b.input('daily','msg1');assert.equal(result.status,'completed');assert.equal(result.text,'answer');assert.equal(result.usage.usedTokens,256);});
test('changed content on the same request id fails before another model turn',async t=>{const f=await fixture(t);await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'one'});await assert.rejects(f.b.deliver('daily',{inputId:'m',text:'two'}),/CONFLICT/);assert.equal(f.calls.prompt,1);});
test('uncertain admission is durable unknown and never automatically replayed',async t=>{const f=await fixture(t);await f.b.session(config());f.calls.failAdmission=true;await assert.rejects(f.b.deliver('daily',{inputId:'m',text:'one'}));assert.equal((await f.b.input('daily','m')).status,'unknown');await f.b.deliver('daily',{inputId:'m',text:'one'});assert.equal(f.calls.prompt,1);});
test('Core tool callbacks keep Core ids and task_create does not create an internal subagent',async t=>{const f=await fixture(t);const s=await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'do work'});const tool=f.calls.toolsByAgent.get(s.remoteSessionId).get('task_create');await tool.execute({title:'t',objective:'o'},{callId:'c1',signal:AbortSignal.timeout(1000)});assert.equal(f.calls.create,1);assert.equal(f.calls.callbacks[0].sessionId,'daily');assert.equal(f.calls.callbacks[0].inputId,'m');assert.equal(f.calls.callbacks[0].tool,'task_create');});
test('Platform task tools restrict task_create to think and separate work-side artifact writes',async t=>{
  const f=await fixture(t);
  const daily=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
  const think=await f.b.session({...config('think'),kind:'think',platformLibraryTools:true,toolScopes:[]});
  const work=await f.b.session({...config('work'),kind:'work',platformLibraryTools:true,toolScopes:[]});
  const origin={channel:'fixture',peer:'synthetic-owner'};
  await assert.rejects(f.b.deliver('daily',{inputId:'invalid',text:'owner',assistantTools:['task_create'],assistantOrigin:origin}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await assert.rejects(f.b.deliver('daily',{inputId:'invalid-read',text:'owner',assistantTools:['task_result_read']}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await assert.rejects(f.b.deliver('think',{inputId:'invalid',text:'think',assistantTools:['task_create']}),/INVALID_PLATFORM_ASSISTANT_ORIGIN/);
  await assert.rejects(f.b.deliver('work',{inputId:'invalid',text:'work',assistantTools:['task_create'],assistantOrigin:origin}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await f.b.deliver('think',{inputId:'think-turn',text:'think',assistantTools:['task_create','task_result_read'],assistantOrigin:origin});
  const thinkTools=f.calls.toolsByAgent.get(think.remoteSessionId);
  const exec={callId:'synthetic-tool',signal:AbortSignal.timeout(1000)};
  await thinkTools.get('task_create').execute({objective:'isolated work'},exec);
  assert.deepEqual(f.calls.callbacks[0],{sessionId:'think',sessionKind:'think',inputId:'think-turn',tool:'task_create',
    args:{objective:'isolated work'},requestId:'think:synthetic-tool',origin});
  await f.b.deliver('work',{inputId:'work-turn',text:'work',assistantTools:['task_artifact_write'],libraryTools:['library_search']});
  const workTools=f.calls.toolsByAgent.get(work.remoteSessionId);
  assert.deepEqual([...workTools.keys()],['library_search','task_artifact_write']);
  await workTools.get('task_artifact_write').execute({name:'artifact',text:'payload'},exec);
  assert.equal(f.calls.callbacks[1].sessionKind,'work');
  assert.equal(f.calls.callbacks[1].origin,undefined);
  f.finish(think.remoteSessionId);await tick();
  await f.b.deliver('think',{inputId:'system-event',text:'result',assistantTools:['task_result_read']});
  assert.deepEqual([...thinkTools.keys()],['task_result_read']);
  assert.ok(daily.id);
});
test('Core emergency callback is available during daily and work turns',async t=>{
  const f=await fixture(t);
  for(const kind of ['daily','work']){
    const s=await f.b.session({...config(kind),kind,platformLibraryTools:true,toolScopes:[]});
    await f.b.deliver(s.id,{inputId:kind+'-alert',text:'fixture',assistantTools:['notify_emergency']});
    const tool=f.calls.toolsByAgent.get(s.remoteSessionId).get('notify_emergency');
    await tool.execute({text:'issue'},{callId:'alert',signal:AbortSignal.timeout(1000)});
    assert.equal(f.calls.callbacks.at(-1).tool,'notify_emergency');
    assert.equal(f.calls.callbacks.at(-1).sessionKind,kind);
    assert.equal(f.calls.callbacks.at(-1).inputId,kind+'-alert');
  }
  const dream=await f.b.session({...config('dream'),kind:'dream',platformLibraryTools:true,toolScopes:[]});
  await assert.rejects(f.b.deliver(dream.id,{inputId:'bad-alert',text:'fixture',assistantTools:['notify_emergency']}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
});
test('dream dialogue tool is isolated to dream sessions',async t=>{
  const f=await fixture(t);
  const daily=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
  const dream=await f.b.session({...config('dream'),kind:'dream',platformLibraryTools:true,toolScopes:[]});
  await assert.rejects(f.b.deliver(daily.id,{inputId:'daily-invalid',text:'fixture',assistantTools:['dream_read_dialogue']}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await assert.rejects(f.b.deliver(dream.id,{inputId:'dream-invalid',text:'fixture',assistantTools:['send_message']}),/INVALID_PLATFORM_ASSISTANT_TOOLS/);
  await f.b.deliver(dream.id,{inputId:'dream-turn',text:'fixture',assistantTools:['dream_read_dialogue']});
  const tools=f.calls.toolsByAgent.get(dream.remoteSessionId);
  assert.deepEqual([...tools.keys()],['dream_read_dialogue']);
  await tools.get('dream_read_dialogue').execute({offset:0},{callId:'page',signal:AbortSignal.timeout(1000)});
  assert.equal(f.calls.callbacks[0].sessionId,dream.id);
  assert.equal(f.calls.callbacks[0].tool,'dream_read_dialogue');
});
test('platform library revise and soft-delete tools are allowed for daily/think and denied for work/dream',async t=>{
  const f=await fixture(t);
  const daily=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
  const think=await f.b.session({...config('think'),kind:'think',platformLibraryTools:true,toolScopes:[]});
  const work=await f.b.session({...config('work'),kind:'work',platformLibraryTools:true,toolScopes:[]});
  const dream=await f.b.session({...config('dream'),kind:'dream',platformLibraryTools:true,toolScopes:[]});
  const writeTools=['library_search','library_read','library_record','library_revise','library_mark_delete','library_cancel_delete'];
  await f.b.deliver(daily.id,{inputId:'daily-lib',text:'hi',libraryTools:writeTools});
  await f.b.deliver(think.id,{inputId:'think-lib',text:'hi',libraryTools:writeTools});
  assert.deepEqual([...f.calls.toolsByAgent.get(daily.remoteSessionId).keys()],writeTools);
  assert.deepEqual([...f.calls.toolsByAgent.get(think.remoteSessionId).keys()],writeTools);
  for(const denied of ['library_revise','library_mark_delete','library_cancel_delete']){
    await assert.rejects(f.b.deliver(work.id,{inputId:'work-bad-'+denied,text:'w',libraryTools:[denied]}),/INVALID_PLATFORM_LIBRARY_TOOLS/);
    await assert.rejects(f.b.deliver(dream.id,{inputId:'dream-bad-'+denied,text:'d',libraryTools:[denied]}),/INVALID_PLATFORM_LIBRARY_TOOLS/);
  }
});
test('accepted or unknown send suppresses duplicate final reply',async t=>{const f=await fixture(t);const s=await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'hello'});await f.calls.toolsByAgent.get(s.remoteSessionId).get('send_message').execute({text:'sent'},{callId:'c',signal:AbortSignal.timeout(1000)});f.finish(s.remoteSessionId,'duplicate');await tick();assert.equal((await f.b.input('daily','m')).text,'');});
test('failed DSH turn is never reported completed',async t=>{const f=await fixture(t);const s=await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'hello'});f.finish(s.remoteSessionId,'partial',{kind:'error',error:{message:'fixture failure'}});await tick();assert.equal((await f.b.input('daily','m')).status,'failed');});
test('daily cancellation preserves inbox as requested and does not stop host',async t=>{const f=await fixture(t);const s=await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'hello'});await f.b.cancel('daily',{keepInbox:true});assert.deepEqual(f.agents.get(s.remoteSessionId).cancelOptions,{keepInbox:true});assert.equal(f.b.closing,undefined);});
test('native usage uses current surface and calls Core event independently',async t=>{const events=[];const f=await fixture(t,{eventCallback:async e=>events.push(e)});const s=await f.b.session(config());f.emit(f.agents.get(s.remoteSessionId),'request/context',{contextWindow:8192});await tick();assert.ok(events.some(e=>e.type==='usage'&&e.sessionId==='daily'&&e.usage.contextWindow===8192));});
test('new Library schema allows facts and optional categories and declares separate raw-chat/SQL tools',()=>{assert.equal(definitions.memory_search.parameters.categories.required,true);assert.equal(definitions.library_search.parameters.categories.required,undefined);assert.ok(definitions.library_search.parameters.categories.items.enum.includes("事实与经历"));assert.ok(definitions.library_chat_history);assert.ok(definitions.library_sql);assert.ok(definitions.library_record.parameters.summary);});
test('HTTP existing-host health requires machine authentication and cannot claim online verified',async t=>{const f=await fixture(t);const server=createBridgeServer(f.b,{token:'a'.repeat(30)});await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));const url=`http://127.0.0.1:${server.address().port}/health`;assert.equal((await fetch(url)).status,401);const body=await (await fetch(url,{headers:{Authorization:'Bearer '+'a'.repeat(30)}})).json();assert.equal(body.connectionMode,'existing-dsh');assert.equal(body.onlineVerified,false);assert.equal(body.modelConnection.credentialSource,'existing-dsh-owned');});

test('host agent/created binds Core tool scopes before any resumed work is released',async t=>{const f=await fixture(t);const s=await f.b.session(config());const a=f.agents.get(s.remoteSessionId);assert.equal(a.system.complete,true);assert.ok(f.calls.toolsByAgent.get(s.remoteSessionId).has('task_create'));assert.equal(f.calls.selectGlobal,0);});
test('health exposes only safe host default selection metadata before real acceptance',async t=>{const f=await fixture(t);const h=await f.b.health();assert.equal(h.defaultModel.model,'native-default');assert.equal(h.modelConnection.source,'existing-dsh');assert.equal(h.modelConnection.onlineVerified,false);assert.equal(h.architecture.coreHoldsModelCredentials,false);});
test('successful model turn records online acceptance, separately from loading the plugin',async t=>{const f=await fixture(t);const s=await f.b.session(config());await f.b.deliver('daily',{inputId:'m',text:'hello'});f.finish(s.remoteSessionId);await tick();assert.equal((await f.b.health()).modelConnection.onlineVerified,true);assert.equal((await f.b.health()).modelConnection.model,'chosen-model');});

test('restart reconciliation reads only the owned Session and proves completed input without another prompt',async t=>{
 const f=await fixture(t);const c=config();const a=await f.b.session(c);await f.b.deliver('daily',{inputId:'m',text:'one'});f.finish(a.remoteSessionId,'persisted');await tick();
 // Simulate the small crash window after the host commits but before adapter checkpoint.
 const saved=f.b.store.get('input','m');f.b.store.set('input','m',{...saved,status:'unknown'});const result=await f.b.input('daily','m');assert.equal(result.status,'completed');assert.equal(result.text,'persisted');assert.equal(f.calls.prompt,1);
});

test('host entry declares every root Context service read by the existing adapter',()=>{
 const source=readFileSync(new URL('../src/existing-dsh.mjs',import.meta.url),'utf8');
 const builtins=new Set(['on','effect','fiber','logger']);
 const names=new Set([...source.matchAll(/this\.ctx\.([A-Za-z][A-Za-z0-9]*)/g)].map(m=>m[1]));
 for(const name of names)if(!builtins.has(name))assert.ok(hostInject.includes(name),`Actual Cordis host requires inject for ${name}`);
 assert.ok(hostInject.includes('agentDefaultModel'),'health default model selection requires injection');
 assert.ok(hostInject.includes('tokenMeter'),'usage measurement requires injection');
});


test('minimal is selected per Core session and reflected by native header and live preset; old omitted spec stays compatible',async t=>{
 const f=await fixture(t),c={...config('minimal-owned'),agentPreset:'minimal',modelOptions:{agentPreset:'minimal'}};
 const first=await f.b.session(c);await f.b.session(c);
 assert.equal(f.calls.create,1);assert.equal(f.calls.createdRequests[0].agentPreset,'minimal');
 const proof=(await f.b.contextInventory(c.id)).promptEvidence;
 assert.equal(proof.configuredAgentPreset,'minimal');assert.equal(proof.nativeAgentPreset,'minimal');assert.equal(proof.nativeSessionAgentPreset,'minimal');
 assert.equal(proof.toolAuthorization.inheritedNativeTools,false);
 await f.b.session(config('legacy-omitted'));
 assert.equal(f.b.store.get('session','legacy-omitted').agentPreset,undefined);
 await f.b.session(config('legacy-omitted'));assert.equal(f.calls.create,2);
});
test('unsupported or conflicting Core preset is rejected before native session creation',async t=>{
 const f=await fixture(t);
 await assert.rejects(f.b.session({...config(),agentPreset:'ptc'}),/INVALID_CORE_AGENT_PRESET/);
 await assert.rejects(f.b.session({...config(),agentPreset:'minimal',modelOptions:{agentPreset:'standard'}}),/AGENT_PRESET_CONFLICT/);
 assert.equal(f.calls.create,0);
});
test('read-only native model catalog requires machine auth and strips raw metadata',async t=>{
 const f=await fixture(t);const server=createBridgeServer(f.b,{token:'m'.repeat(30)});await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));
 const url=`http://127.0.0.1:${server.address().port}/models`;
 assert.equal((await fetch(url)).status,401);
 const response=await fetch(url,{headers:{Authorization:'Bearer '+'m'.repeat(30)}}),value=await response.json();
 assert.equal(response.status,200);assert.equal(value.default.provider,'native-provider');assert.equal(value.groups.length,1);assert.ok(!JSON.stringify(value).includes('SYNTHETIC_SECRET'));
 assert.deepEqual(value.agentPresets,[{id:'standard',available:true},{id:'minimal',available:true}]);assert.equal(f.calls.selectGlobal,0);assert.equal(f.calls.create,0);
});


test('explicit v1 prompt policy is normalized before storing and does not migrate legacy omitted session specs',async t=>{
 const f=await fixture(t),legacy=config('legacy-policy');await f.b.session(legacy);
 assert.equal(Object.hasOwn(f.b.store.get('session','legacy-policy'),'promptPolicy'),false);
 const request={...config('new-policy'),promptPolicy:{version:1}};await f.b.session(request);await f.b.session(request);
 const saved=f.b.store.get('session','new-policy');assert.deepEqual(saved.promptPolicy.standard.overrides,[]);assert.equal(saved.promptPolicy.runtime.time.mode,'inherit');assert.deepEqual(request.promptPolicy,{version:1});
 assert.equal(f.agents.get(saved.remoteId).runtimeContextSuppressed,undefined);assert.deepEqual(f.agents.get(saved.remoteId).restriction,{allow:[]});assert.equal(f.calls.create,2);
});
test('missing native render API and invalid explicit policy fail before host session creation',async t=>{
 const f=await fixture(t);
 await assert.rejects(f.b.session({...config('bad-policy'),promptPolicy:null}),/INVALID_CORE_PROMPT_POLICY/);
 await assert.rejects(f.b.session({...config('missing-hook'),promptPolicy:{version:1,runtime:{time:{mode:'template',text:'literal time'}}}}),/HOST_NATIVE_PROMPT_RENDER_PATCH_REQUIRED/);
 assert.equal(f.calls.create,0);
});
test('safe prompt-policy capability endpoint is authenticated, source-derived and never exposes stored session content',async t=>{
 const f=await fixture(t,{nativePromptRenderCapabilities:{time:1,agentInstructions:1,planMode:99,runtimeContext:0,privateValue:'SHOULD_NOT_LEAK'}});
 await f.b.session({...config(),promptSections:[{id:'private-role',placement:'system',version:1,text:'PRIVATE_ROLE_SENTINEL'}]});
 const server=createBridgeServer(f.b,{token:'p'.repeat(30)});await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));
 const url=`http://127.0.0.1:${server.address().port}/prompt-policy/capabilities`;
 assert.equal((await fetch(url)).status,401);const response=await fetch(url,{headers:{Authorization:'Bearer '+'p'.repeat(30)}}),body=await response.json();
 assert.equal(response.status,200);assert.deepEqual(body.hostCapabilities,{time:1,agentInstructions:1,planMode:0,runtimeContext:0,modelSelection:0,workingDirectory:0,sessionTitle:0});assert.ok(body.catalog.agentInstructions.parts.fileHeader);
 assert.ok(!JSON.stringify(body).includes('PRIVATE_ROLE_SENTINEL'));assert.ok(!JSON.stringify(body).includes('SHOULD_NOT_LEAK'));assert.equal(f.calls.create,1);
 assert.equal((await f.b.health()).architecture.promptPolicy,'versioned-legacy-or-native-per-mode');
});
test('native render capability loader resolves seven actual module exports and cannot be set by user policy',async t=>{
 const root=await mkdtemp(join(tmpdir(),'xixi-native-api-'));t.after(()=>rm(root,{recursive:true,force:true,maxRetries:3}));
 const names=['@deepseek-ai/dsh-time-context','@deepseek-ai/dsh-agent-instructions','@deepseek-ai/dsh-plan-mode','@deepseek-ai/dsh-agent-loop','@deepseek-ai/dsh-agent','@deepseek-ai/dsh-working-directory','@deepseek-ai/dsh-session-title-first-prompt-llm'],files=new Map();
 for(const [index,name] of names.entries()){const path=join(root,index+'.mjs');await writeFile(path,index===0?'export const NATIVE_PROMPT_RENDER_API=1;':index===1?'export const NATIVE_PROMPT_RENDER_API=2;':index===6?'export const NATIVE_AUX_PROMPT_RENDER_API=1;':'export const unrelated=true;');files.set(name,path);}
 const seen=[];const flags=await loadNativePromptRenderCapabilities({resolve(name){seen.push(name);assert.ok(files.has(name));return files.get(name);}});
 assert.deepEqual(seen,names);assert.deepEqual(flags,{time:1,agentInstructions:0,planMode:0,runtimeContext:0,modelSelection:0,workingDirectory:0,sessionTitle:1});
});


test('real host capability flags are passed through to v1 installation before binding an owned Agent',async t=>{
 const f=await fixture(t,{nativePromptRenderCapabilities:{time:1,agentInstructions:1,planMode:1,runtimeContext:1}});
 const c={...config('render-capability-owned'),promptPolicy:{version:1,runtime:{time:{mode:'template',text:'Synthetic configured time'}}}};
 const result=await f.b.session(c);assert.equal(f.calls.create,1);assert.equal(f.b.store.get('session',c.id).promptPolicy.runtime.time.mode,'template');assert.deepEqual(f.agents.get(result.remoteSessionId).restriction,{allow:[]});
});


test('title auxiliary hook uses durable Core ownership and frozen policy even after live Agent unload',async t=>{
 const f=await fixture(t,{nativePromptRenderCapabilities:{sessionTitle:1}});
 const request={...config('owned-title-worker'),promptPolicy:{version:1,runtime:{sessionTitle:{mode:'template',templates:{system:{text:'FROZEN {{target_words}}',templateSyntax:'core'},inputIntro:{text:'FROZEN INTRO'}}}}}};
 const owned=await f.b.session(request);
 request.promptPolicy.runtime.sessionTitle.templates.system.text='FUTURE ONLY';
 f.agents.delete(owned.remoteSessionId); // Worker is late; no live Agent lookup is allowed.
 const rendered=f.ctx.bail('native-aux-prompt/render',{kind:'sessionTitle',sessionId:owned.remoteSessionId,system:'native system',inputIntro:'native intro',variables:{target_words:5,target_cjk_characters:10}});
 assert.deepEqual(rendered,{system:'FROZEN 5',inputIntro:'FROZEN INTRO'});
 assert.equal(f.ctx.bail('native-aux-prompt/render',{kind:'sessionTitle',sessionId:'ordinary-native-session',variables:{target_words:5}}),undefined);
 const proof=f.b.store.get('native-aux-prompt-observed','owned-title-worker');assert.equal(proof.source,'owned-frozen-session-policy');assert.deepEqual(Object.keys(proof.partSha256),['system','inputIntro']);assert.ok(!JSON.stringify(proof).includes('FROZEN INTRO'));
 await f.b.session({...config('legacy-title'),promptPolicy:undefined});const legacy=f.b.store.get('session','legacy-title');
 assert.equal(f.ctx.bail('native-aux-prompt/render',{kind:'sessionTitle',sessionId:legacy.remoteId,variables:{}}),undefined);
});

test('bad attachment falls back to text and the next turn is accepted',async t=>{
 const f=await fixture(t),s=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
 f.ctx.attachments={async saveImages(){throw Error('bad image')}};
 const image={inputId:'bad',text:'keep me',images:[{data:'YWJj',mimeType:'image/png'}]};
 const status=await f.b.deliver('daily',image);
 assert.match(status.attachmentWarning,/未能载入/);
 assert.equal(f.b.store.get('input','bad').input.images,undefined);
 await f.b.deliver('daily',image);
 assert.equal(f.calls.prompt,1);
 f.finish(s.remoteSessionId);await tick();
 assert.equal((await f.b.deliver('daily',{inputId:'next',text:'hello'})).status,'running');
});
test('pre-submit failure is terminal and does not lock the session',async t=>{
 const f=await fixture(t);await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
 const bind=f.b.bindPlatformTools.bind(f.b);
 f.b.bindPlatformTools=()=>{throw Error('before submit')};
 await assert.rejects(f.b.deliver('daily',{inputId:'first',text:'a'}),/before submit/);
 assert.equal((await f.b.input('daily','first')).status,'failed');
 f.b.bindPlatformTools=bind;
 assert.equal((await f.b.deliver('daily',{inputId:'next',text:'b'})).status,'running');
});
test('authenticated delivery and steering accept a 3 MiB attachment',async t=>{
 const f=await fixture(t);const daily=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
 let received,blocks;
 f.ctx.attachments={async saveImages(items){received=items[0].data.length;return [{id:'fixture'}]}};
 const prompt=f.ctx.sessionController.prompt;
 f.ctx.sessionController.prompt=r=>{blocks=r.content;return prompt(r)};
 const token='x'.repeat(32),server=createBridgeServer(f.b,{token});
 await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));
 const url='http://127.0.0.1:'+server.address().port+'/sessions/daily/';
 const assistantOrigin={channel:'fixture',peer:'owner'};
 const images=[{data:Buffer.alloc(3*1024*1024).toString('base64'),mimeType:'image/png'}];
 const post=(path,payload)=>fetch(url+path,{
   method:'POST',headers:{Authorization:'Bearer '+token},body:JSON.stringify(payload),
 });
 const response=await post('deliver',{inputId:'img',text:'hi',assistantOrigin,images});
 assert.equal(response.status,200);assert.equal(received,3*1024*1024);assert.equal(blocks[1].type,'image');
 const steered=await post('steer',{inputId:'more-img',parentInputId:'img',text:'second image',assistantOrigin,images});
 assert.equal(steered.status,200);
 assert.equal((await steered.json()).status,'accepted');
 const pending=f.agents.get(daily.remoteSessionId).inbox.nextStep.shift();
 assert.equal(pending.content[1].type,'image');
});

test('dream tools report the active scope and reject feedback, review stays silent',async t=>{
  const f=await fixture(t);
  const dream=await f.b.session({...config('dream'),kind:'dream',platformLibraryTools:true,toolScopes:[]});
  await assert.rejects(f.b.deliver(dream.id,{inputId:'bad-feedback',text:'test',libraryTools:['library_feedback']}),/INVALID_PLATFORM_LIBRARY_TOOLS/);
  const assistantTools=['system_inspect','dream_read_dialogue','task_result_read','task_artifact_read'];
  await f.b.deliver(dream.id,{inputId:'dream-read',text:'test',assistantTools,libraryTools:['library_list','library_read','library_search']});
  const tools=f.calls.toolsByAgent.get(dream.remoteSessionId);
  const result=await tools.get('system_inspect').execute({},{callId:'inspect'});
  assert.ok(result.data.platformTools.includes('task_result_read'));
  assert.ok(!result.data.platformTools.includes('library_feedback'));
  assert.equal(f.calls.callbacks.length,0);
  const daily=await f.b.session({...config(),platformLibraryTools:true,toolScopes:[]});
  await f.b.deliver(daily.id,{inputId:'review',text:'test',assistantTools:['system_inspect'],libraryTools:['library_feedback']});
  const review=f.calls.toolsByAgent.get(daily.remoteSessionId);
  assert.ok(review.has('library_feedback'));
  for(const key of ['send_message','send_file','send_image','ask_think','wakeup_schedule'])assert.ok(!review.has(key));
});

for(const status of ['sent','unknown','failed'])test('platform work keeps conclusion after file '+status,async t=>{
  const f=await fixture(t,{callback:async()=>({ok:status==='sent',data:{status}})});
  const s=await f.b.session({id:'worker',kind:'work',platformLibraryTools:true,toolScopes:[]});
  await f.b.deliver(s.id,{inputId:'job',text:'run',assistantTools:['send_file']});
  await f.calls.toolsByAgent.get(s.remoteSessionId).get('send_file').execute({paths:['x']},{callId:'c'});
  f.finish(s.remoteSessionId,'complete conclusion');await tick();
  assert.equal((await f.b.input(s.id,'job')).text,'complete conclusion');
});
for(const evidence of ['ended','inbox','none'])test('delivery checks old input '+evidence,async t=>{
  const f=await fixture(t),s=await f.b.session(config());
  await f.b.deliver(s.id,{inputId:'old',text:'first'});
  const records=f.history.get(s.remoteSessionId);
  if(evidence==='ended'){
    f.finish(s.remoteSessionId,'retained');await tick();
    f.b.store.set('input','old',{...f.b.store.get('input','old'),status:'unknown',text:''});
    await f.b.deliver(s.id,{inputId:'next',text:'next'});
    assert.equal((await f.b.input(s.id,'old')).text,'retained');
  }else{
    records.splice(evidence==='none'?0:records.findIndex(r=>r.event.type==='user/message'));
    const before=f.b.store.get('input','old');
    f.b.getAgent=()=>assert.fail('must not activate');
    await assert.rejects(f.b.deliver(s.id,{inputId:'next',text:'next'}),/SESSION_HAS_UNSETTLED_INPUT daily old/);
    assert.deepEqual(f.b.store.get('input','old'),before);
    assert.equal(f.calls.prompt,1);
  }
});

test('owner decision follows consumed steering, not arrival time',async t=>{
  const f=await fixture(t,{callback:async ({tool})=>({ok:true,data:{status:tool==='no_reply'?'no_reply':'sent'}})});
  const s=await f.b.session({id:'guard',kind:'daily',platformLibraryTools:true,toolScopes:[]});
  const assistantOrigin={channel:'onebot:test',peer:'owner'};
  await f.b.deliver(s.id,{inputId:'first',text:'one',assistantTools:['send_message','no_reply'],assistantOrigin});
  const agent=f.agents.get(s.remoteSessionId), tools=f.calls.toolsByAgent.get(agent.id);
  const stop=()=>f.ctx.bail('agent/turn-stopping',{agent,signal:new AbortController().signal});
  f.emit(agent,'assistant/message',{content:[{type:'text',text:'not delivered'}]});
  stop();
  assert.equal(agent.inbox.nextStep.shift().source.kind,'xixi-reply-check');
  await f.b.steer(s.id,{inputId:'second',parentInputId:'first',text:'two',assistantOrigin,requireReply:true});
  await tools.get('send_message').execute({text:'first'},{callId:'a'});
  f.emit(agent,'user/message',agent.inbox.nextStep.shift());
  stop();
  assert.equal(agent.inbox.nextStep.shift().source.kind,'xixi-reply-check');
  await tools.get('no_reply').execute({},{callId:'b'});
  stop();
  assert.equal(agent.inbox.nextStep.length,0);
  f.finish(agent.id);await tick();
  assert.equal((await f.b.input(s.id,'first')).status,'completed');
});

test('unresolved owner input fails after bounded correction',async t=>{
  const f=await fixture(t);
  const s=await f.b.session({id:'guard',kind:'daily',platformLibraryTools:true,toolScopes:[]});
  await f.b.deliver(s.id,{inputId:'missing',text:'one',assistantTools:['send_message','no_reply']});
  const agent=f.agents.get(s.remoteSessionId);
  for(let i=0;i<3;i++){
    f.ctx.bail('agent/turn-stopping',{agent,signal:new AbortController().signal});
    assert.equal(agent.inbox.nextStep.length,i<2?1:0);
    agent.inbox.nextStep.shift();
  }
  f.finish(agent.id);await tick();
  assert.equal((await f.b.input(s.id,'missing')).status,'failed');
});

for(const outcome of ['sent','unknown','lost','failed']){
  test('merged owner inputs and send outcome '+outcome,async t=>{
    const f=await fixture(t,{callback:async ()=>{
      if(outcome==='lost')throw Error('lost');
      return {ok:outcome==='sent',data:{status:outcome}};
    }});
    const s=await f.b.session({id:'guard',kind:'daily',platformLibraryTools:true,toolScopes:[]});
    const agent=f.agents.get(s.remoteSessionId),assistantOrigin={channel:'onebot:test',peer:'owner'};
    await f.b.deliver(s.id,{inputId:'first',text:'one',assistantTools:['send_message','no_reply'],assistantOrigin});
    await f.b.steer(s.id,{inputId:'second',parentInputId:'first',text:'two',assistantOrigin,requireReply:true});
    f.emit(agent,'user/message',agent.inbox.nextStep.shift());
    const send=f.calls.toolsByAgent.get(agent.id).get('send_message').execute({text:'both'},{callId:'a'});
    if(outcome==='lost')await assert.rejects(send,/lost/);else await send;
    f.ctx.bail('agent/turn-stopping',{agent,signal:new AbortController().signal});
    assert.equal(agent.inbox.nextStep.length,outcome==='failed'?1:0);
    f.finish(agent.id);await tick();
    assert.equal((await f.b.input(s.id,'first')).status,outcome==='sent'?'completed':'failed');
  });
}
