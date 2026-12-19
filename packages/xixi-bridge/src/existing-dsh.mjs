/** Core protocol adapter hosted INSIDE an already running DSH Context.
 * No Context, model client, credential reader or agent-loop is constructed here.
 */
import { randomUUID, createHash } from 'node:crypto';
import { resolve } from 'node:path';
import { BridgeStore } from './store.mjs';
import { configuredSystemText, installCorePrompt, normalizeNativeCompaction } from './core-prompt.mjs';
import { KeyedSerial, claim, snapshot, canonicalJSON } from './coordination.mjs';
import { IsolatedOperations } from './isolated.mjs';
import { definitions, PLATFORM_AUTONOMY_TOOLS, PLATFORM_DIALOGUE_TOOLS } from './tool-definitions.mjs';
import { safeModelCatalog } from './native-settings.mjs';
import { normalizePromptPolicy, renderPresentationTemplate, RUNTIME_PRESENTATION_PRODUCERS, promptPolicyCapabilities as safePromptPolicyCapabilities } from './prompt-policy.mjs';
import { normalizeFragments } from './context.mjs';
import { normalizePromptSections, sectionText, presentation } from './presentation.mjs';
import { validateLibraryMode, isLibraryToolName, requireAvailableMaintenance } from './capabilities.mjs';

const READ_NAMES = Object.keys(definitions).filter(n => /^(?:memory_search|library_(?:search|list|get|glossary|diary|sources|chat_history|chat_search|schema|sql|query|terms|read)|history_|task_(?:status|result_read|artifact_read))/.test(n));
const TERMINAL = new Set(['completed','failed','stopped','quarantined']);
const PLATFORM_LIBRARY_WRITE_TOOLS = ['library_feedback','library_record','library_revise','library_mark_delete','library_cancel_delete'];
const PLATFORM_LIBRARY_TOOLS = ['library_list','library_search','library_read',...PLATFORM_LIBRARY_WRITE_TOOLS];
const TASK_READ_TOOLS = ['task_status','task_result_read','task_artifact_read'];
const PLATFORM_MEDIA_TOOLS = ['send_image','send_file'];
const PLATFORM_OUTBOUND_TOOLS = new Set(['send_message',...PLATFORM_MEDIA_TOOLS]);
const PLATFORM_ASSISTANT_TOOLS = {
  daily:['no_reply','system_inspect','send_message',...PLATFORM_MEDIA_TOOLS,'ask_think','notify_emergency',...PLATFORM_AUTONOMY_TOOLS],
  think:['system_inspect','send_message',...PLATFORM_MEDIA_TOOLS,'message_daily','task_create','task_cancel','task_list','session_list','session_read',...TASK_READ_TOOLS,'notify_emergency',...PLATFORM_AUTONOMY_TOOLS],
  work:[...TASK_READ_TOOLS,'task_artifact_write',...PLATFORM_MEDIA_TOOLS,'notify_emergency'],
  dream:['system_inspect','task_result_read','task_artifact_read','dream_read_dialogue'],
};
const platformTools = input => [...(input?.libraryTools??[]), ...(input?.assistantTools??[])];
const hash = v => createHash('sha256').update(JSON.stringify(v)).digest('hex');
const validId = id => typeof id === 'string' && /^[A-Za-z0-9_.:-]{1,180}$/.test(id);
const textOf = e => (e?.data?.message?.content ?? e?.data?.content ?? []).filter(x=>x.type==='text').map(x=>x.text).join('');
const signal = () => AbortSignal.timeout(15000);
const presetOf = config => {
  const direct=config?.agentPreset,option=config?.modelOptions?.agentPreset;
  if(direct!==undefined&&option!==undefined&&direct!==option)throw Error('AGENT_PRESET_CONFLICT');
  const preset=direct??option??'standard';
  if(!['standard','minimal'].includes(preset))throw Error('INVALID_CORE_AGENT_PRESET');
  return preset;
};

export class ExistingDshBridge {
  static async open(ctx, options = {}) {
    for (const name of ['sessionController','agents','sessions','llm','tools','systemPrompt'])
      if (!ctx[name]) throw Error(`EXISTING_DSH_CAPABILITY_MISSING:${name}`);
    if (typeof options.defineTool !== 'function') throw Error('HOST_DEFINE_TOOL_REQUIRED');
    if(typeof options.acquireLease!=='function')throw Error('HOST_DATA_LEASE_REQUIRED');
    const lease = await options.acquireLease(resolve(options.root));
    try {
      const b = new ExistingDshBridge(ctx, options, lease);
      return b;
    } catch(e) { await lease.release(); throw e; }
  }
  constructor(ctx, options, lease) {
    this.ctx=ctx; this.lease=lease; this.root=lease.root; this.store=new BridgeStore(this.root);
    this.cwd=options.cwd; this.defineTool=options.defineTool; this.createUserMessage=options.createUserMessage;
    this.mountDailyWebTools=options.mountDailyWebTools;
    this.callback=options.callback; this.eventCallback=options.eventCallback;
    const dailyNativeTools=options.dailyNativeTools??['web_search'];
    if(!Array.isArray(dailyNativeTools)||dailyNativeTools.some(name=>!['web_search','web_fetch'].includes(name)))
      throw Error('INVALID_DAILY_NATIVE_TOOL_ALLOWLIST');
    this.dailyNativeTools=[...new Set(dailyNativeTools)];
    this.provider='existing-dsh'; this.dshVersion=options.dshVersion ?? '0.2.2-rc.2';
    this.validationModel=options.validationModel;
    this.compactionPresentationApi=options.compactionPresentationApi??0;
    this.nativePromptRenderCapabilities=Object.freeze(Object.fromEntries(RUNTIME_PRESENTATION_PRODUCERS.map(name=>[name,options.nativePromptRenderCapabilities?.[name]===1?1:0])));
    this.handles=new Map(); this.serial=new KeyedSerial(); this.operations=new IsolatedOperations(this);
    this.installationId=this.store.get('host','installation') ?? this.store.set('host','installation',randomUUID());
    // Merely loading this plugin never resumes/reads a pre-existing user Session.
    // Unknown in-flight effects are reconciled on explicit Core status queries.
    for (const r of this.store.all('input')) if(['preparing','accepted','running'].includes(r.status))
      this.store.set('input',r.inputId,r.submissionStarted===false?{...r,status:'failed',error:'Stopped before submission'}:{...r,status:'unknown',error:'DSH plugin restarted; reconcile the owned durable Session before retrying'});
    this.offCompactionPrompt=ctx.on('compaction/prompt',({agent,purpose})=>{
      const id=this.store.get('remote-map',agent.id),config=id&&this.store.get('session',id);
      if(!config?.nativeCompaction)return undefined;
      const text=config.nativeCompaction[purpose];
      if(text===undefined)return undefined;
      if(typeof text!=='string'||(purpose==='instruction'&&!text.trim()))throw Error('CORE_COMPACTION_PRESENTATION_INVALID');
      this.store.set('compaction-prompt-observed',id,{purpose,sha256:createHash('sha256').update(text).digest('hex'),
        version:config.nativeCompaction.versions?.[purpose],observedAt:new Date().toISOString()});
      return text;
    });
    // Auxiliary title workers can outlive their live Agent. Bind only by the
    // installation's durable remote-map and its immutable stored session policy.
    // The original message JSON never enters this event or the template renderer.
    this.offNativeAuxPrompt=ctx.on('native-aux-prompt/render',request=>{
      if(this.closing||request?.kind!=='sessionTitle'||typeof request.sessionId!=='string')return;
      const id=this.store.get('remote-map',request.sessionId),frozen=id&&this.store.get('session',id);
      if(!frozen||frozen.remoteId!==request.sessionId)return;
      const choice=frozen.promptPolicy?.runtime?.sessionTitle;
      if(choice?.mode!=='template')return;
      const rendered={};
      for(const part of ['system','inputIntro']){
        const template=choice.templates?.[part];
        if(template)rendered[part]=renderPresentationTemplate(template,request.variables);
      }
      if(!Object.keys(rendered).length)return;
      this.store.set('native-aux-prompt-observed',id,{kind:'sessionTitle',
        policySha256:createHash('sha256').update(canonicalJSON(frozen.promptPolicy)).digest('hex'),
        partSha256:Object.fromEntries(Object.entries(rendered).map(([part,text])=>[part,createHash('sha256').update(text).digest('hex')])),
        observedAt:new Date().toISOString(),source:'owned-frozen-session-policy'});
      return rendered;
    });
    this.offReplyGuard=ctx.on('agent/turn-stopping',({agent,signal})=>{
      if(this.closing||signal.aborted)return;
      const id=this.store.get('remote-map',agent.id);
      if(!id)return;
      const inputId=this.store.get('active-input',id);
      const row=inputId&&this.store.get('input',inputId);
      if(!row?.replyPending||row.status!=='running'||row.ending||row.sendUncertain)return;
      // Two corrective steps at most. settle() rejects an unresolved completion.
      if((row.replyChecks??0)>=2)return;
      this.store.set('input',inputId,{...row,replyChecks:(row.replyChecks??0)+1});
      agent.steer(this.createUserMessage({source:{kind:'xixi-reply-check',parentInputId:inputId},
        content:[{type:'text',text:'【系统】最新主人来信尚未处理。直接输出不会送达，请调用 send_message 实际回复。确实无需回应才调用 no_reply。'}]}));
    });
    this.offEvent=ctx.on('session/event',(session,event)=>this.onEvent(session,event));
    this.offCreated=ctx.on('agent/created',async({agent})=>{const id=this.store.get('remote-map',agent.id);if(id)await this.bindAgent(id,agent);});
  }
  scopes(c) {
    const names=c.toolScopes ?? (c.kind==='daily' ? Object.keys(definitions) : []);
    if(!Array.isArray(names)||names.some(n=>!Object.hasOwn(definitions,n))) throw Error('INVALID_TOOL_SCOPES');
    return [...new Set(names)].filter(n=>!PLATFORM_DIALOGUE_TOOLS.has(n) && (c.libraryMode!=='deferred'||!isLibraryToolName(n)) &&
      (n!=='task_artifact_write'||c.kind==='work') &&
      (!['service_restart','session_new','task_cancel'].includes(n)||c.kind==='daily') &&
      (!['idle','dream','maintenance'].includes(c.kind)||READ_NAMES.includes(n)));
  }
  async session(config) {
    config=snapshot(config);
    if(!validId(config?.id)) throw Error('INVALID_SESSION_ID');
    validateLibraryMode(config.libraryMode);requireAvailableMaintenance(config);
    const agentPreset=presetOf(config); // Do not add a default field to old durable idempotence specifications.
    config.kind ??= 'daily'; if(!['daily','think','work','idle','dream','maintenance'].includes(config.kind))throw Error('INVALID_SESSION_KIND'); config.promptSections=normalizePromptSections(config.promptSections??[]);
    config.contextFragments=normalizeFragments(config.contextFragments??[]); this.scopes(config);
    if(config.platformLibraryTools && (config.platformLibraryTools!==true || !['daily','think','idle','dream','work'].includes(config.kind) || config.toolScopes?.length!==0))
      throw Error('INVALID_PLATFORM_TOOL_SESSION');
    if(config.preferredReasoningEffort!==undefined&&(!config.platformLibraryTools||
      !['none','low','medium','high'].includes(config.preferredReasoningEffort)))throw Error('INVALID_PREFERRED_REASONING_EFFORT');
    if(config.promptPolicy!==undefined){
      config.promptPolicy=normalizePromptPolicy(config.promptPolicy);
      for(const producer of RUNTIME_PRESENTATION_PRODUCERS){
        if(config.promptPolicy.runtime[producer].mode==='template'&&this.nativePromptRenderCapabilities[producer]!==1)
          throw Object.assign(Error('HOST_NATIVE_PROMPT_RENDER_PATCH_REQUIRED: '+producer),{code:'HOST_NATIVE_PROMPT_RENDER_PATCH_REQUIRED'});
      }
      if(agentPreset==='minimal'&&config.promptPolicy.minimal.mode==='inherit'&&configuredSystemText(config))
        throw Object.assign(Error('CORE_MINIMAL_INHERIT_HAS_SYSTEM_TEXT'),{code:'CORE_MINIMAL_INHERIT_HAS_SYSTEM_TEXT'});
    }

    if(config.nativeCompaction!==undefined){
      config.nativeCompaction=normalizeNativeCompaction(config.nativeCompaction);
      if(this.compactionPresentationApi!==1)throw Error('HOST_COMPACTION_PRESENTATION_PATCH_REQUIRED');
    }
    return this.serial.run('session:'+config.id,async()=>{
      claim(this.store,'session-spec',config.id,config);
      if(this.store.get('session-release',config.id))throw Error('SESSION_RELEASED');
      let saved=this.store.get('session',config.id);
      if(!saved){
        const remoteId='xixi-'+hash([this.installationId,config.id]).slice(0,40);
        saved=this.store.set('session',config.id,{...config,remoteId});
        this.store.set('remote-map',remoteId,config.id);
        const created=await this.ctx.sessionController.create({sessionId:remoteId,agentPreset,...(this.cwd?{cwd:this.cwd}:{})});
        if(created.sessionId!==remoteId)throw Error('DSH_SESSION_ID_CONFLICT');
      }
      const agent=await this.getAgent(config.id);await this.ctx.sessions.flush(agent.session);
      return {id:config.id,state:'idle',remoteSessionId:saved.remoteId,agentPreset,connectionMode:'existing-dsh'};
    });
  }
  async getAgent(id) {
    const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');
    if(this.store.get('session-release',id))throw Error('SESSION_RELEASED');
    const cached=this.handles.get(id);
    if(cached && this.ctx.agents.get(c.remoteId)===cached.agent)return cached.agent;
    const resolved=await this.ctx.sessionController.resolveAgent(c.remoteId);
    if(resolved.error)throw resolved.error;
    const agent=resolved.agent;if(!agent||agent.id!==c.remoteId)throw Error('DSH_AGENT_ID_MISMATCH');
    return this.bindAgent(id,agent);
  }
  async bindAgent(id,agent){
    const c=this.store.get('session',id);if(!c||agent.id!==c.remoteId)throw Error('SESSION_NOT_OWNED_BY_CORE');
    if(this.handles.get(id)?.agent===agent)return agent;
    const current=agent.model.current();
    let selected=current;
    if(c.model||c.preferredReasoningEffort){
      let provider=c.provider??c.modelOptions?.provider??current?.provider;
      let model=c.model??current?.model;
      if(!provider||!model){
        const catalog=await this.ctx.sessionController.modelCatalog();
        provider??=catalog.default.provider;model??=catalog.default.model;
      }
      let reasoningEffort=c.modelOptions?.reasoningEffort;
      if(c.preferredReasoningEffort){
        const info=await this.ctx.llm.resolveModelInfo(provider,model);
        const supported=(info?.reasoning?.efforts??[]).map(item=>typeof item==='string'?item:item.id);
        const candidates={none:['none','off'],low:['low','minimal','none','off'],
          medium:['medium','high','low','off','none'],high:['high','max','xhigh','medium','low','off','none']};
        reasoningEffort=candidates[c.preferredReasoningEffort].find(effort=>supported.includes(effort));
      }
      selected={provider,model,...(reasoningEffort!==undefined?{reasoningEffort}:{})};
      await this.ctx.llm.resolveCallConfig(selected);
      // The public selectModel Remote also saves the HOST default. Do not use it.
      agent.model.select(selected);
    }
    if(c.modelOptions?.maxTokens!==undefined){
      if(!Number.isSafeInteger(c.modelOptions.maxTokens)||c.modelOptions.maxTokens<1)throw Error('INVALID_MAX_TOKENS');
      agent.options.maxTokens=c.modelOptions.maxTokens;
    }
    const disposers=[];
    disposers.push(installCorePrompt(agent.ctx,agent,c,details=>
      this.store.set('prompt-assembly',id,{...(this.store.get('prompt-assembly',id)??{}),...details,observedAt:new Date().toISOString(),nativeContextsSuppressed:c.promptPolicy===undefined}),this.nativePromptRenderCapabilities));
    // Scope only this Agent: do not alter the human-facing DSH tool registry.
    const tools=agent.ctx.tools;
    const registered=tools.view?.(agent)?.restrictableNames;
    if(!['work','think'].includes(c.kind)){
      const requested=c.kind==='daily'&&c.platformLibraryTools?this.dailyNativeTools:[];
      const allow=requested.filter(name=>registered?.has(name));
      disposers.push(tools.restrict({allow}));
      const missing=requested.filter(name=>!allow.includes(name));
      if(missing.length&&this.mountDailyWebTools)disposers.push(this.mountDailyWebTools(agent.ctx,missing));
    }else if(c.kind==='think'&&c.platformLibraryTools&&registered?.has('send_message')){
      // Core's per-turn registration still provides send_message when the turn allows it.
      disposers.push(tools.restrict({deny:['send_message']}));
    }
    const handle={agent,disposers,platformToolNames:[],platformDisposers:[]};
    this.handles.set(id,handle);
    if(c.platformLibraryTools){
      const inputId=this.store.get('active-input',id), active=inputId&&this.store.get('input',inputId);
      if(active&&!TERMINAL.has(active.status))this.bindPlatformTools(id,platformTools(active.input));
    }else for(const name of this.scopes(c))disposers.push(this.registerTool(id,agent,c,name));
    return agent;
  }
  bindPlatformTools(id,names){
    const handle=this.handles.get(id), config=this.store.get('session',id);
    if(names.length===handle.platformToolNames.length&&names.every((name,index)=>name===handle.platformToolNames[index]))return;
    for(const dispose of handle.platformDisposers)dispose();
    handle.platformDisposers=[];
    handle.platformToolNames=[];
    for(const name of names)handle.platformDisposers.push(this.registerTool(id,handle.agent,config,name));
    handle.platformToolNames=names;
  }
  registerTool(id,agent,c,name){
      const d=definitions[name];
      return agent.ctx.tools.register(this.defineTool({name,...d,output:{schema:{type:'json'},render:(_a,v)=>{
        const page=v?.data;
        const text=name==='task_result_read'&&v?.ok&&page
          ? [page.text,page.nextOffset==null?'':`正文下一页 offset：${page.nextOffset}`,
            page.artifactRefs?.join('\n'),page.nextArtifactOffset==null?'':`产物下一页 artifactOffset：${page.nextArtifactOffset}`]
            .filter(Boolean).join('\n\n')
          : JSON.stringify(v);
        return [{type:'text',text}];
      }},execute:async(args,exec)=>{
        const inputId=this.store.get('active-input',id);
        if(!inputId||this.store.get('task-control',id)?.stopRequested)throw Error('CORE_INPUT_NOT_ACTIVE_OR_STOPPED');
        const input=c.platformLibraryTools?this.store.get('input',inputId):undefined;
        if(input&&TERMINAL.has(input.status))throw Error('CORE_INPUT_NOT_ACTIVE_OR_STOPPED');
        const scopes=c.platformLibraryTools?platformTools(input?.input):this.scopes(this.store.get('session',id));
        if(!scopes?.includes(name))throw Error('CORE_TOOL_SCOPE_DENIED');
        if(name==='system_inspect')return {ok:true,data:{sessionKind:c.kind,platformTools:scopes,
          library:scopes.includes('library_search')?'五类活跃条目，原话和日记不参与检索。':'本轮无检索',
          dialogue:scopes.includes('dream_read_dialogue')?'本批原话和本批任务结论':undefined}};
        const isOutbound=PLATFORM_OUTBOUND_TOOLS.has(name);
        const requestId=isOutbound?'send-'+hash([id,inputId,exec.callId]):id+':'+exec.callId;
        const legacySend=isOutbound&&!c.platformLibraryTools;
        // Only old clients echo final text to QQ. Keep their suppression on this input.
        const rememberLegacySend=delta=>{
          const row=this.store.get('input',inputId);
          this.store.set('input',inputId,{...row,legacySends:(row.legacySends??0)+delta});
        };
        if(legacySend)rememberLegacySend(1);
        this.store.set('work-tool',requestId,{sessionId:id,inputId,name,status:'running'});
        const origin=input?.input.assistantOrigin;
        let result;
        try{
          result=await this.callback({sessionId:id,sessionKind:c.kind,inputId,tool:name,args,requestId,...(origin?{origin}:{})},exec.signal);
        }catch(error){
          // A lost callback response can hide a successful QQ delivery.
          const row=this.store.get('input',inputId);
          if(isOutbound&&row?.replyPending)this.store.set('input',inputId,{...row,sendUncertain:true});
          throw error;
        }
        if(isOutbound||name==='no_reply'){
          const row=this.store.get('input',inputId);
          const state=result?.data?.status??result?.state;
          if(row?.replyPending&&result?.ok===true&&state===(isOutbound?'sent':'no_reply'))
            this.store.set('input',inputId,{...row,replyPending:false});
          else if(row?.replyPending&&isOutbound&&['unknown','sending'].includes(state))
            this.store.set('input',inputId,{...row,sendUncertain:true});
        }
        if(legacySend){
          const status=result?.state??result?.data?.state??result?.data?.status??result?.state??result?.status;
          if(result?.ok===false&&!['unknown','sending'].includes(status))rememberLegacySend(-1);
        }
        this.store.set('work-tool',requestId,{sessionId:id,inputId,name,status:'completed'});
        if(name==='task_artifact_write'){
          const ref=result?.data?.artifactRef??result?.artifactRef;
          if(result?.ok!==false&&typeof ref==='string')this.store.set('work-artifact',ref,{sessionId:id,ref});
        }
        return result;
      }}));
  }
  async deliver(id,input) {
    if(this.closing)throw Error('BRIDGE_CLOSING');
    if(this.store.get('session-maintenance-stop',id))throw Error('MAINTENANCE_STOPPED');
    if(this.store.get('task-control',id)?.stopRequested)throw Error('TASK_STOPPED');
    if(!validId(input?.inputId)||typeof input.text!=='string')throw Error('INVALID_INPUT');
    input=snapshot(input); normalizePromptSections(input.promptSections??[]); normalizeFragments(input.contextFragments??[]); presentation(input);
    return this.serial.run('deliver:'+id,async()=>{
      const old=this.store.get('input',input.inputId);
      if(old){if(old.sessionId!==id||(old.inputHash??hash(old.input))!==hash(input))throw Error('INPUT_ID_CONFLICT');return this.input(id,input.inputId);}
      const activeId=this.store.get('active-input',id),active=activeId&&this.store.get('input',activeId);
      if(this.store.get('input-abort',input.inputId)===id)return {status:'stopped',beforeSubmission:true};
      if(active&&!TERMINAL.has(active.status)){
        // Only durable evidence for this input can release the session. Do not resume its inbox.
        if(active.sessionId===id)await this.reconcile(id,activeId,{terminalOnly:true}).catch(()=>{});
        if(!TERMINAL.has(this.store.get('input',activeId)?.status))
          throw Error(`SESSION_HAS_UNSETTLED_INPUT ${id} ${activeId}`);
      }
      const agent=await this.getAgent(id);
      const c=this.store.get('session',id);
      if(input.libraryTools!==undefined&&(!c.platformLibraryTools||!Array.isArray(input.libraryTools)||
        input.libraryTools.some(name=>!PLATFORM_LIBRARY_TOOLS.includes(name)||(!['daily','think'].includes(c.kind)&&PLATFORM_LIBRARY_WRITE_TOOLS.includes(name)))||input.libraryTools.length!==new Set(input.libraryTools).size))
        throw Error('INVALID_PLATFORM_LIBRARY_TOOLS');
      if(input.assistantTools!==undefined&&(!c.platformLibraryTools||!Array.isArray(input.assistantTools)||
        input.assistantTools.some(name=>!PLATFORM_ASSISTANT_TOOLS[c.kind]?.includes(name))||input.assistantTools.length!==new Set(input.assistantTools).size))
        throw Error('INVALID_PLATFORM_ASSISTANT_TOOLS');
      if(input.assistantTools?.includes('task_create')&&(!input.assistantOrigin||typeof input.assistantOrigin.channel!=='string'||typeof input.assistantOrigin.peer!=='string'))
        throw Error('INVALID_PLATFORM_ASSISTANT_ORIGIN');
      const start=this.store.get('session-started',id)?'':sectionText(c.promptSections,'start');
      const runSections=input.presentationText===undefined?sectionText(input.promptSections??c.promptSections,'run'):'';
      const runFragments=(input.contextFragments??c.contextFragments).filter(f=>f.placement==='run').map(f=>f.text).join('\n\n');
      const content=[start,runSections,runFragments,presentation(input)].filter(Boolean).join('\n\n');
      // Keep the digest for duplicate admission without retaining another copy of image bytes.
      const {images,...metadata}=input;
      this.store.set('input',input.inputId,{sessionId:id,inputId:input.inputId,input:metadata,replyPending:input.assistantTools?.includes('no_reply')??false,inputHash:hash(input),submissionStarted:false,status:'preparing',cursor:agent.session.seq,output:''});
      this.store.set('active-input',id,input.inputId);
      let submitting=false;
      try{
        if(c.platformLibraryTools)this.bindPlatformTools(id,platformTools(input));
        const {blocks,attachmentWarning}=await this.inputBlocks(content,images);
        if(attachmentWarning)
          this.store.set('input',input.inputId,{...this.store.get('input',input.inputId),attachmentWarning});
        if(this.store.get('input-abort',input.inputId)===id){
          await this.settle(id,input.inputId,{kind:'aborted'});
          return {...(await this.input(id,input.inputId)),beforeSubmission:true};
        }
        this.store.set('input',input.inputId,{...this.store.get('input',input.inputId),submissionStarted:true});
        submitting=true;
        await this.ctx.sessionController.prompt({sessionId:c.remoteId,requestId:input.inputId,mode:'queue',content:blocks},signal());
        await this.ctx.sessions.flush(agent.session);
        this.store.set('session-started',id,true);
        const r=this.store.get('input',input.inputId);
        if(r.status==='preparing')this.store.set('input',input.inputId,{...r,status:'accepted'});
        return this.input(id,input.inputId);
      }catch(e){
        const r=this.store.get('input',input.inputId);
        if(!TERMINAL.has(r.status))this.store.set('input',input.inputId,{...r,status:submitting?'unknown':'failed',
           error:submitting?'Prompt admission failed or outcome is uncertain; query durable status before retrying':'Rejected before prompt submission'});
        throw e;
      }
    });
  }
  async inputBlocks(content,images){
    const blocks=[{type:'text',text:content}];
    if(!images?.length)return {blocks};
    try{
      if(!Array.isArray(images)||images.length>4)throw Error('IMAGE_COUNT');
      const refs=await this.ctx.attachments.saveImages(images.map(img=>{
        const data=Buffer.from(img.data,'base64');
        if(!data.length||data.length>10*1024*1024)throw Error('IMAGE_SIZE');
        return {data,mediaType:img.mimeType,...(img.name?{name:img.name}:{})};
      }));
      if(refs.length!==images.length)throw Error('IMAGE_COUNT');
      for(const ref of refs)blocks.push({type:'image',attachment:ref});
      return {blocks};
    }catch{
      const attachmentWarning='本轮图片未能载入。请告知主人，并继续处理可读文字，不要推测图片内容。';
      blocks[0].text+='\n\n'+attachmentWarning;
      return {blocks,attachmentWarning};
    }
  }
  async steer(id,input){
    if(!validId(input?.inputId)||!validId(input?.parentInputId)||typeof input.text!=='string')
      throw Error('INVALID_STEERING_INPUT');
    return this.serial.run('deliver:'+id,async()=>{
      const c=this.store.get('session',id);
      if(!c?.platformLibraryTools||c.kind!=='daily')throw Error('DAILY_SESSION_REQUIRED');
      const {inputId,parentInputId,assistantOrigin,images}=input;
      const digest=hash(input), old=this.store.get('owner-steer',inputId);
      if(old){
        if(old.sessionId!==id||old.digest!==digest)throw Error('INPUT_ID_CONFLICT');
        return this.steerStatus(id,inputId);
      }
      const agent=this.handles.get(id)?.agent;
      const active=()=>{
        const record=this.store.get('input',parentInputId);
        return !this.closing&&this.store.get('active-input',id)===parentInputId&&
          record?.status==='running'&&!record.ending&&agent?.status==='running';
      };
      if(!active())return {status:'deferred'};
      // A background turn cannot acquire owner tools halfway through.
      const parent=this.store.get('input',parentInputId).input;
      if(input.requireReply&&!parent.assistantTools?.includes('no_reply'))return {status:'deferred'};
      const origin=parent.assistantOrigin;
      if(!origin||origin.channel!==assistantOrigin?.channel||origin.peer!==assistantOrigin?.peer)
        throw Error('STEERING_ORIGIN_MISMATCH');
      const {blocks,attachmentWarning}=await this.inputBlocks(presentation(input),images);
      // Keep the running turn and its tool authorization. The last check and the
      // native enqueue run synchronously so a late input cannot start a new turn.
      if(!active())return {status:'deferred'};
      agent.steer(this.createUserMessage({source:{kind:'xixi-owner-steer',steerId:inputId,parentInputId},content:blocks}));
      await this.ctx.sessions.flush(agent.session);
      this.store.set('owner-steer',inputId,{sessionId:id,digest,attachmentWarning});
      return this.steerStatus(id,inputId);
    });
  }
  steerStatus(id,inputId){
    const record=this.store.get('owner-steer',inputId);
    return record?.sessionId===id
      ? {status:'accepted',...(record.attachmentWarning?{attachmentWarning:record.attachmentWarning}:{})}
      : {status:'unknown'};
  }
  onEvent(session,event){
    const id=this.store.get('remote-map',session.id);if(!id||this.closing)return;
    if(event.type==='system/message'){
      const actual=textOf(event),expected=configuredSystemText(this.store.get('session',id));
      const sha256=createHash('sha256').update(actual).digest('hex');
      const effective=this.store.get('prompt-assembly',id)?.effectiveSystemSha256??createHash('sha256').update(expected).digest('hex');
      this.store.set('prompt-system-observed',id,{sha256,chars:actual.length,
        matchesConfigured:actual===expected,matchesEffective:sha256===effective,observedAt:new Date().toISOString(),source:'native-system-message-event'});
    }
    if(event.type==='request/context')this.store.set('request-context',id,event.data);
    if(event.type==='compaction/end'){this.store.set('native-compaction',id,true);this.store.set('generation',id,(this.store.get('generation',id)??0)+1);}
    if(['request/context','request/usage','step/end','compaction/end'].includes(event.type))void this.publishUsage(id,event.type==='compaction/end').catch(()=>this.store.set('usage-error',id,{at:Date.now(),error:'Usage update failed'}));
    const inputId=this.store.get('active-input',id),r=inputId&&this.store.get('input',inputId);
    if(!r||TERMINAL.has(r.status))return;
    if(event.type==='user/message'&&event.data?.source?.rpcId===inputId)this.store.set('input',inputId,{...r,status:'running'});
    // Invalidate the previous decision only when the model consumes fresh owner input.
    if(event.type==='user/message'&&event.data?.source?.kind==='xixi-owner-steer'&&
       event.data.source.parentInputId===inputId&&r.input.assistantTools?.includes('no_reply'))
      this.store.set('input',inputId,{...r,replyPending:true,replyChecks:0});
    if(event.type==='assistant/message')this.store.set('input',inputId,{...r,output:textOf(event)});
    if(event.type==='turn/end'){
      this.store.set('input',inputId,{...r,ending:true});
      const agent=this.handles.get(id)?.agent;
      const pending=agent?.inbox.nextStep;
      // A failed step can leave steering in the native inbox. Core records those
      // inputs as interrupted rather than letting them spill into a later turn.
      for(let index=(pending?.length??0)-1;index>=0;index--){
        const source=pending[index].source;
        if(source?.kind==='xixi-owner-steer'&&source.parentInputId===inputId)
          agent.inbox.splice('next-step',index,1,[]);
      }
      void this.serial.run('settle:'+id,async()=>{
        await this.ctx.sessions.flush(session);await this.settle(id,inputId,event.data.reason);
      }).catch(()=>{});
    }
  }
  async settle(id,inputId,reason){
    const r=this.store.get('input',inputId);if(!r||TERMINAL.has(r.status))return r;
    if(reason.kind==='completed'&&r.replyPending)
      reason={kind:'failed',error:'Owner input missing confirmed delivery or no_reply'};
    const sent=r.legacySends>0;
    const result={...r,status:reason.kind==='completed'?'completed':reason.kind==='aborted'?'stopped':'failed',text:sent?'':r.output??'',usage:await this.usage(id),nativeCompaction:!!this.store.get('native-compaction',id),...(reason.kind==='completed'?{}:{error:JSON.stringify(reason)})};
    if(reason.kind==='completed'){const c=this.store.get('session',id),a=this.ctx.agents.get(c.remoteId);this.store.set('host','online-verification',{onlineVerified:true,verifiedAt:new Date().toISOString(),provider:a?.model.current()?.provider,model:a?.model.current()?.model,method:'completed-existing-dsh-turn'});}
    return this.store.set('input',inputId,result);
  }
  async reconcile(id,inputId,{terminalOnly=false}={}){
    const c=this.store.get('session',id),r=this.store.get('input',inputId);if(!c||!r)return;
    // Read only the Session created by this installation; never list/search user Sessions.
    const records=[];let beforeSeq;
    for(let page=0;page<100;page++){
      const result=await this.ctx.sessionController.events({address:{kind:'session',sessionId:c.remoteId},maxMessages:100,...(beforeSeq===undefined?{}:{beforeSeq})},signal());
      records.unshift(...result.records);if(!result.hasMore||!result.records.length)break;
      beforeSeq=result.records[0].event.seq;if(beforeSeq<=r.cursor)break;
    }
    const events=records.map(x=>x.event).filter(e=>e.seq>=r.cursor);
    const user=events.find(e=>e.type==='user/message'&&e.data?.source?.rpcId===inputId);
    if(user){
      const after=events.filter(e=>e.seq>user.seq);
      const end=after.find(e=>e.type==='turn/end'||(e.type==='user/message'&&e.data?.source?.rpcId
        &&e.data.source.kind!=='xixi-owner-steer'));
      if(end?.type==='turn/end'&&end.data?.reason?.kind){
        const output=after.filter(e=>e.seq<end.seq&&e.type==='assistant/message').map(textOf).at(-1)??r.output??'';
        const latest=this.store.get('input',inputId);
        if(TERMINAL.has(latest.status))return latest;
        this.store.set('input',inputId,{...latest,output});
        return this.settle(id,inputId,end.data.reason);
      }
    }
    if(terminalOnly)return;
    const inbox={'next-turn':[],'next-step':[]};
    for(const e of events)if(e.type==='agent/inbox/spliced'&&inbox[e.data.target])inbox[e.data.target].splice(e.data.start,e.data.removedCount??0,...(e.data.inserted??[]));
    const queued=Object.values(inbox).some(items=>items.some(m=>m.source?.rpcId===inputId));
    if(user){
      this.store.set('input',inputId,{...r,status:this.ctx.agents.get(c.remoteId)?.status==='running'?'running':'unknown',error:'Claimed input has no durable turn end; awaiting terminal evidence'});
    }else if(queued){
      this.store.set('input',inputId,{...r,status:'accepted',recoveryEvidence:{durablePendingInput:true,claimed:false}});
      // The durable inbox proves this exact input was never claimed. Activate the
      // owned Agent to consume its original queued message; never submit it again.
      await this.getAgent(id);
    }
    // Absence is not permission to replay after an ambiguous admission.
  }
  async input(id,inputId){
    const r=this.store.get('input',inputId);
    if(this.store.get('input-abort',inputId)===id&&(!r||r.submissionStarted===false))
      return {status:'stopped',beforeSubmission:true};
    if(!r||r.sessionId!==id)return {status:'not_found'};
    if(r.status==='unknown')await this.reconcile(id,inputId).catch(()=>{});
    const latest=this.store.get('input',inputId);const {input,output,legacySends,...status}=latest;return status;
  }
  async waitInput(id,inputId){
    for(let n=0;n<600;n++){
      const r=await this.input(id,inputId);if(TERMINAL.has(r.status)||['unknown','not_found'].includes(r.status))return r;
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    return {status:'running',inputId};
  }
  async state(id){
    const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');
    const s=await this.ctx.sessionController.state({sessionId:c.remoteId},signal());
    return {id,generation:this.store.get('generation',id)??0,kind:c.kind,agentPreset:presetOf(c),status:s.running?'running':'idle',busy:s.running,inbox:s.queue?.length??0,pendingInput:s.pendingInput,remoteSessionId:c.remoteId};
  }
  async usage(id){
    const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');
    const agent=this.ctx.agents.get(c.remoteId),context=this.store.get('request-context',id);
    const measuredAt=new Date().toISOString();
    if(!agent||!this.ctx.tokenMeter?.measure)return {source:'unavailable',measuredAt};
    const m=this.ctx.tokenMeter.measure(agent.session);
    const selection=agent.model.current();
    const info=context?.contextWindow?undefined:(selection?await this.ctx.llm.resolveModelInfo(selection.provider,selection.model):undefined);
    return {usedTokens:m.totalTokens,contextWindow:context?.contextWindow??info?.context?.contextWindow??info?.contextWindow,source:'dsh',estimated:true,method:'existing DSH tokenMeter; current surface estimate, not cumulative billing',measuredAt,...(this.store.get('usage-event',id)?{usageSamples:[this.store.get('usage-event',id)]}:{})};
  }
  async publishUsage(id,compaction){
    const measured=await this.usage(id),{usageSamples,...usage}=measured;if(!usage.contextWindow)return;
    const old=this.store.get('usage-event',id);if(!old||usage.usedTokens>old.usedTokens)this.store.set('usage-event',id,usage);
    const peak=this.store.get('usage-event',id);
    if(!this.eventCallback)return;
    await this.eventCallback({type:'usage',sessionId:id,usage:peak});await this.eventCallback({type:'usage',sessionId:id,usage});
    if(compaction)await this.eventCallback({type:'native_compaction',sessionId:id,usage});
  }
  async cancel(id,{keepInbox=true,inputId}={}){
    if(typeof keepInbox!=='boolean')throw Error('INVALID_KEEP_INBOX');
    if(inputId===undefined){
      const agent=await this.getAgent(id);
      agent.cancel({kind:'user'},{keepInbox});
      await agent.whenIdle();
      await this.ctx.sessions.flush(agent.session);
      return this.state(id);
    }
    const owned=this.store.get('session',id);
    let interruptedAgent;
    if(!keepInbox&&validId(inputId)&&owned?.platformLibraryTools&&owned.kind==='daily'){
      const input=this.store.get('input',inputId);
      if(!input||(input.sessionId===id&&input.submissionStarted===false&&!TERMINAL.has(input.status)))
        this.store.set('input-abort',inputId,id);
      else if(input.status==='running'&&this.store.get('active-input',id)===inputId){
        // The turn may already be running while delivery is still flushing its admission.
        interruptedAgent=this.handles.get(id)?.agent;
        interruptedAgent?.cancel({kind:'user'},{keepInbox:false});
      }
    }
    return this.serial.run('deliver:'+id,async()=>{
      const active=this.store.get('active-input',id),record=active&&this.store.get('input',active);
      if(this.store.get('input-abort',inputId)===id)return {...(await this.state(id)),beforeSubmission:true};
      if(active!==inputId||!record||TERMINAL.has(record.status))return this.state(id);
      const agent=await this.getAgent(id);
      if(agent!==interruptedAgent)agent.cancel({kind:'user'},{keepInbox});
      await agent.whenIdle();
      await this.ctx.sessions.flush(agent.session);
      // Finish the matching abort's durable event before admitting a new input.
      await this.serial.run('settle:'+id,async()=>{
        const latest=this.store.get('input',inputId);
        if(!TERMINAL.has(latest.status))await this.reconcile(id,inputId);
      });
      const state=await this.state(id);
      const latest=this.store.get('input',inputId);
      if(!keepInbox&&!state.busy&&!state.inbox&&!state.pendingInput&&!TERMINAL.has(latest.status))
        await this.settle(id,inputId,{kind:'aborted'});
      return state;
    });
  }
  async remindWork(id,{inputId,noticeId,text}){
    if(!validId(inputId)||!validId(noticeId)||typeof text!=='string'||!text.trim()||text.length>500)
      throw Error('INVALID_WORK_NOTICE');
    return this.serial.run('deliver:'+id,async()=>{
      const c=this.store.get('session',id);
      if(!c?.platformLibraryTools||c.kind!=='work')throw Error('WORK_SESSION_REQUIRED');
      const input=this.store.get('input',inputId);
      if(input&&TERMINAL.has(input.status))return {status:'finished'};
      if(this.store.get('active-input',id)!==inputId||!input)throw Error('WORK_INPUT_NOT_READY');
      const agent=await this.getAgent(id);
      if(this.store.get('work-notice',noticeId)===id)return {status:'accepted'};
      if(agent.status!=='running')throw Error('WORK_INPUT_NOT_RUNNING');
      const seen=agent.session.snapshotEvents().some(event=>
        (event.data?.message??event.data)?.source?.noticeId===noticeId||
        (event.type==='agent/inbox/spliced'&&event.data?.inserted?.some(message=>message.source?.noticeId===noticeId)));
      if(!seen)agent.inject(this.createUserMessage({source:{kind:'xixi-work-notice',noticeId},
        content:[{type:'text',text:'【Core 工作超期提醒】'+text}]}));
      await this.ctx.sessions.flush(agent.session);
      this.store.set('work-notice',noticeId,id);
      return {status:'accepted'};
    });
  }
  async dialogue(id){
    const c=this.store.get('session',id);
    if(!c?.platformLibraryTools||!['daily','think','work'].includes(c.kind))throw Error('CORE_DIALOGUE_SESSION_REQUIRED');
    const response=await this.ctx.sessionController.events({address:{kind:'session',sessionId:c.remoteId},maxMessages:40},signal());
    const items=response.records.map(record=>record.event).filter(event=>['user/message','assistant/message'].includes(event.type))
      .slice(-12).map(event=>({role:event.type==='user/message'?'input':'assistant',text:textOf(event).slice(0,1500)}));
    return {sessionId:id,kind:c.kind,items};
  }
  async quarantine(id,inputId,{stop=false}={}){
    if(stop)await this.cancel(id,{keepInbox:false});const r=await this.input(id,inputId),s=await this.state(id);
    if(TERMINAL.has(r.status)||r.status==='not_found')return {...r,safeToRelease:!s.busy&&s.inbox===0};
    return {...r,status:'unknown',safeToRelease:false,safeToContinue:false,evidence:{idle:!s.busy,inbox:s.inbox,reason:'No durable terminal result proven; effects not replayed'}};
  }
  async releaseSession(id){
    const s=await this.state(id);const used=this.store.all('input').some(r=>r.sessionId===id);
    if(s.busy||s.inbox||used)return {status:'blocked',safeToRelease:false};
    this.store.set('session-release',id,true);return {status:'released',safeToRelease:true};
  }
  async contextInventory(id){
    const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');
    const text=configuredSystemText(c),agent=this.ctx.agents.get(c.remoteId);
    const nativeTools=agent?.session.requestHeader?.()?.tools?.map(t=>t.name)??[];
    return {sessionId:id,remoteSessionId:c.remoteId,promptSections:c.promptSections,fragments:c.contextFragments,
      policy:c.promptPolicy===undefined?'Legacy r10 complete Core prompt; existing session policy retained':'Version 1: standard native sections with explicit overrides, or minimal single complete persona; tools and runtime facts remain host-owned',
      promptEvidence:{configuredSystemSha256:createHash('sha256').update(text).digest('hex'),configuredSystemChars:text.length,
        effectiveSystemSha256:this.store.get('prompt-assembly',id)?.effectiveSystemSha256??createHash('sha256').update(text).digest('hex'),
        configuredAgentPreset:presetOf(c),nativeAgentPreset:agent&&this.ctx.agentPresets?.composedPreset(agent.ctx)||null,
        nativeSessionAgentPreset:agent?.session.header?.agentPreset??null,
        frozenPromptVersions:Object.fromEntries((c.promptSections??[]).map(section=>[section.id,section.version])),
        toolAuthorization:{source:'Core session and active input',inheritedNativeTools:c.kind==='work',platformTools:platformTools(this.store.get('input',this.store.get('active-input',id)??'')?.input)},
        observedSystem:this.store.get('prompt-system-observed',id)??null,assembly:this.store.get('prompt-assembly',id)??null,
        nativeRequestToolNames:nativeTools,configuredNativeCompactionVersions:c.nativeCompaction?.versions??null,observedCompaction:this.store.get('compaction-prompt-observed',id)??null,nativeAuxiliary:this.store.get('native-aux-prompt-observed',id)??null}};
  }
  async history(id){const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');return this.ctx.sessionController.events({address:{kind:'session',sessionId:c.remoteId},maxMessages:100},signal());}
  async surface(id){const c=this.store.get('session',id);if(!c)throw Error('SESSION_NOT_OWNED_BY_CORE');return this.ctx.sessionController.projections({sessionId:c.remoteId},signal());}
  async pluginInventory(){return {host:'dsh',connectionMode:'existing-dsh',plugins:[{id:'xixi-existing-dsh-bridge',name:'既有 DSH 接线',enabled:true,loaded:true,tools:Object.keys(definitions)}],failures:[]};}
  async updatePlugin(){throw Error('EXISTING_DSH_PLUGIN_CONFIGURATION_IS_ADMIN_MANAGED');}
  async modelCatalog(){
    try {
      const catalog=safeModelCatalog(await this.ctx.sessionController.modelCatalog());
      const roster=await this.ctx.agentPresets.list();
      if(!Array.isArray(roster))throw Error('INVALID_PRESET_ROSTER');
      return {...catalog,agentPresets:['standard','minimal'].map(id=>{
        const row=roster.find(p=>p?.id===id);return {id,available:Boolean(row&&row.broken===undefined)};
      })};
    } catch(error) {
      if(error?.code==='NATIVE_MODEL_CATALOG_SCHEMA_INVALID')throw error;
      throw Object.assign(Error('The existing DSH model catalog is unavailable.'),{code:'DSH_MODEL_CATALOG_UNAVAILABLE'});
    }
  }
  async promptPolicyCapabilities(){
    const capabilities=safePromptPolicyCapabilities(this.nativePromptRenderCapabilities);
    if(this.compactionPresentationApi===1)capabilities.hostCapabilities.compaction=1;
    return snapshot(capabilities);
  }
  async modelConnectionHealth(){
    const defaultModel=this.ctx.agentDefaultModel?.currentSelection?.();
    const verification=this.store.get('host','online-verification')??{onlineVerified:false};
    const connection={source:'existing-dsh',configured:true,defaultModel,connectionMode:'existing-dsh',endpoint:'loopback',version:this.dshVersion,
      ...verification,credentialSource:'existing-dsh-owned',meaning:'configured describes the existing host connection; onlineVerified requires an observed completed model turn'};
    if(this.validationModel)return {...connection,validationModel:this.validationModel,onlineVerified:false,
      syntheticTurnObserved:verification.onlineVerified,credentialSource:'synthetic-fixture',meaning:'isolated DSH against a loopback synthetic model only'};
    return connection;
  }
  async health(){const modelConnection=await this.modelConnectionHealth();return {ok:!this.closing,name:'XixiBridge',connectionMode:'existing-dsh',endpoint:'loopback',dshVersion:this.dshVersion,defaultModel:modelConnection.defaultModel,architecture:{runtimeOwner:'existing-dsh',bridgeHostedBy:'dsh',coreHoldsModelCredentials:false,promptPolicy:'versioned-legacy-or-native-per-mode',nativePromptRenderApi:this.nativePromptRenderCapabilities,toolAuthorization:'work inherits host tools; other sessions mask inherited tools',compactionPresentationApi:this.compactionPresentationApi},onlineVerified:modelConnection.onlineVerified,modelConnection,capabilities:['create','resume','followup','cancel-keepInbox','current-pressure','native-compaction','Core-owned-tools','tasks','prompt-policy-capabilities']};}
  maintenance(r){return this.operations.maintenance(r);}
  task(r){return this.operations.task(r);}
  taskStatus(id){return this.operations.taskStatus(id);}
  cancelTask(id){return this.operations.cancelTask(id);}
  async maintenanceStatus(id,attempt=0){
    const sid=attempt?`maint-${id}-attempt-${attempt}`:`maint-${id}`;
    if(!this.store.get('session',sid))return {status:'idle',safeToRelease:true,evidence:{notCreated:true}};
    const r=await this.input(sid,`${sid}:request`),s=await this.state(sid);return {...r,safeToRelease:TERMINAL.has(r.status)&&!s.busy&&s.inbox===0};
  }
  async stopMaintenance(id,attempt=0){const sid=attempt?`maint-${id}-attempt-${attempt}`:`maint-${id}`;if(!this.store.get('session',sid))return this.maintenanceStatus(id,attempt);this.store.set('session-maintenance-stop',sid,true);const outcome=await this.quarantine(sid,`${sid}:request`,{stop:true});this.store.set('maintenance-control',`maintenance:${id}:attempt:${attempt}`,outcome);return outcome;}
  async close(){
    this.closing=true;this.offCreated?.();this.offCompactionPrompt?.();this.offNativeAuxPrompt?.();
    // Stop only Core-owned live Agents before lifting their scoped restrictions.
    // Never leave a running Core Agent to fall through to the host global tools.
    for(const [id,h] of this.handles){
      if(h.agent.status!=='idle'){h.agent.cancel({kind:'user'},{keepInbox:false});await h.agent.whenIdle();await this.ctx.sessions.flush(h.agent.session);}
      const inputId=this.store.get('active-input',id),r=inputId&&this.store.get('input',inputId);
      if(r&&!TERMINAL.has(r.status))await this.reconcile(id,inputId).catch(()=>{});
    }
    this.offReplyGuard?.();
    this.offEvent?.();
    for(const h of this.handles.values())for(const dispose of [...h.platformDisposers,...h.disposers])dispose();
    this.handles.clear();this.store.close();await this.lease.release();
    // The host DSH Context, agents, model adapters and login remain owned by DSH.
  }
}
