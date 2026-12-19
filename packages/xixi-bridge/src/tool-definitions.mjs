// Pure tool contracts shared with the existing DSH host plugin. No model/runtime imports.
const str = (description) => ({ type: "string", required: true, description });
export const PLATFORM_AUTONOMY_TOOLS = ["wakeup_schedule", "wakeup_list", "wakeup_cancel"];
export const PLATFORM_DIALOGUE_TOOLS = new Set(["library_feedback", "system_inspect", "ask_think", "message_daily", "session_list", "session_read", "task_list", ...PLATFORM_AUTONOMY_TOOLS]);
export const definitions = {
  system_inspect: {description:"查看本轮实际开放的 Core 工具和检索范围。",parameters:{}},
  library_feedback: {description:"可选，非必要不用。确实帮我理解、决定或避免打扰用 useful，仍对但想少浮现用 less，normal 撤销少提。看到、点开、复述不算有用。",parameters:{itemId:str("记忆编号"),action:{type:"string",required:true,enum:["useful","less","normal"]}}},
  library_record: {description:"Save important content via the unified Library writer. Materials require an explicit summary; other categories do not.",parameters:{category:str("One of 事实与经历/认识与判断/兴趣/黑话与名词解释/资料"),body:str("Full content"),title:{type:"string"},summary:{type:"string"},tags:{type:"array",items:{type:"string"}},aliases:{type:"array",items:{type:"string"}},starred:{type:"boolean"},eventTime:{type:"string",description:"已知发生时间，带时区 ISO 格式，未知省略"},needsReview:{type:"boolean"},sourceRefs:{type:"array",items:{type:"string"}},requestId:{type:"string"}}},
  library_revise: {description:"Revise an item using its exact version, keeping keyword and vector indexes in sync.",parameters:{itemId:str("Item ID"),expectedVersion:{type:"integer",required:true},body:{type:"string"},title:{type:"string"},category:{type:"string"},summary:{type:"string"},summaryUnchanged:{type:"boolean"},status:{type:"string",enum:["active","inactive"]},tags:{type:"array",items:{type:"string"}},aliases:{type:"array",items:{type:"string"}},starred:{type:"boolean"},eventTime:{type:"string",description:"已知发生时间，带时区 ISO 格式，未知省略"},needsReview:{type:"boolean"}}},
  library_search: {description:"主动查询五类记忆，默认全部。资料正文用 library_read。",parameters:{query:str("Query"),categories:{type:"array",items:{type:"string",enum:["事实与经历","认识与判断","兴趣","黑话与名词解释","资料"]}},limit:{type:"integer"},offset:{type:"integer"},tags:{type:"array",items:{type:"string"}}}},
  library_list: {description:"分页浏览目录，做梦不带筛选时自动续看。",parameters:{category:{type:"string"},status:{type:"string",enum:["active","inactive"]},needsReview:{type:"boolean"},limit:{type:"integer"},offset:{type:"integer"},tags:{type:"array",items:{type:"string"}}}},
  library_get: {description:"Read a Library item by stable ID, with optional bounded page.",parameters:{itemId:str("Item ID"),offset:{type:"integer"},limit:{type:"integer"},version:{type:"integer"}}},
  library_glossary: {description:"Look up jargon or aliases explicitly.",parameters:{query:{type:"string"},keywords:{type:"array",items:{type:"string"}},limit:{type:"integer"},offset:{type:"integer"}}},
  library_diary: {description:"Read independent diary records by date or ID; diaries do not participate in ordinary search.",parameters:{date:{type:"string"},id:{type:"string"},from:{type:"string"},to:{type:"string"},limit:{type:"integer"},offset:{type:"integer"}}},
  library_sources: {description:"Expand provenance into original chat or material references.",parameters:{itemId:{type:"string"},sourceRef:{type:"string"},limit:{type:"integer"},offset:{type:"integer"}}},
  dream_read_dialogue: {
    description: "Read archived dialogue from this dream's fixed range across dates. Start with offset 0, then pass next as the arguments for later pages. Use only returned record IDs as references.",
    parameters: { offset: { type: "integer" }, charOffset: { type: "integer" } }
  },
  library_chat_history: {description:"Read original chat in time order with references expanded and natural text assembled. No SQL required.",parameters:{date:{type:"string"},from:{type:"string"},to:{type:"string"},sessionId:{type:"string"},messageId:{type:"string"},before:{type:"integer"},after:{type:"integer"},limit:{type:"integer"},offset:{type:"integer"},cursor:{type:"string"},maxChars:{type:"integer"}}},
  library_chat_search: {description:"Search original chat text separately from ordinary memories.",parameters:{query:str("Literal search text"),from:{type:"string"},to:{type:"string"},limit:{type:"integer"},offset:{type:"integer"}}},
  library_schema: {description:"Inspect the Library SQLite schema for complex read-only queries.",parameters:{}},
  library_sql: {description:"Execute bounded read-only SQL. All writes must use unified Library tools so versions and indexes remain consistent.",parameters:{sql:str("Read-only SELECT or WITH query"),params:{type:"array",items:{type:"json"}},limit:{type:"integer"}}},
  library_mark_delete: {description:"Mark an item for deletion without permanent removal. Sources are preserved.",parameters:{itemId:str("Item ID"),expectedVersion:{type:"integer",required:true},reason:{type:"string"}}},
  library_cancel_delete: {description:"Cancel a deletion mark using the current item version.",parameters:{itemId:str("Item ID"),expectedVersion:{type:"integer",required:true}}},

  service_restart: {
    description:"Request a managed service restart. Core durably saves recovery state; accepted does not mean the restart completed.",
    parameters:{target:{type:"string",required:true,enum:["core","bridge","all"]}},
  },
  session_new: {
    description:"Request a new daily session after the current turn. Core owns the handoff and queues messages during maintenance.",
    parameters:{},
  },
  task_cancel: {
    description:"Request stopping an independent Core task. Unknown means stop is not yet proven; do not repeat its external work.",
    parameters:{taskId:str("Core task ID")},
  },
  ask_think: {
    description:"以建议或想法的形式，把需要深度分析、查证或统筹的事交给认真思考状态的自己（内部自言自语，不会发给主人）。把背景、目标和我的判断说清楚，由认真思考的我全权决定怎么处理；工具只确认排队。",
    parameters:{text:str("给认真思考状态的自己的想法与建议")},
  },
  message_daily: {
    description:"以建议、备忘或商量的形式，把结论、思路、进展或待确认事项发给平时状态的自己（内部自言自语，不会直接发给主人），结合当下聊天语境决定怎么跟主人说。",
    parameters:{text:str("给平时状态的自己的思路与建议")},
  },
  session_list: {
    description:"查看 Core 当前常规会话与思考会话编号。工作会话编号可通过 task_list 获取。",
    parameters:{},
  },
  session_read: {
    description:"查看 Core 管理会话的近期正文，最多 12 条。请提供 session_list 或 task_list 给出的会话编号。",
    parameters:{sessionId:str("Core 会话编号")},
  },
  task_list: {
    description:"查看近期 Core 工作、状态与工作会话编号。",
    parameters:{limit:{type:"integer"}},
  },
  wakeup_schedule: {
    description: "为自己或另一个会话设置持久化闹钟。delayMinutes 和 at 必须二选一，可以预约任意未来日期。",
    parameters: {
      note: str("下次醒来要看的备忘，1—500 字"),
      delayMinutes: {type: "number", description: "距现在的分钟数，默认至少 1 分钟"},
      at: {type: "string", description: "带时区的日期和时刻，例如 2027-12-10T09:00:00+08:00"},
      target: {type: "string", enum: ["daily", "think"], description: "唤醒哪个会话，默认唤醒自己"},
    },
  },
  wakeup_list: {
    description: "查看闹钟。默认按计划时刻列出待触发闹钟，使用 nextOffset 翻页。",
    parameters: {status: {type: "string", enum: ["pending", "all"]}, limit: {type: "integer"}, offset: {type: "integer"}},
  },
  wakeup_cancel: {
    description: "取消一个尚未触发的闹钟。",
    parameters: {wakeupId: str("闹钟编号")},
  },
  notify_emergency: {
    description: "Ask Core to send one high-priority ntfy alert to the preconfigured owner topic for an urgent issue that needs attention now, such as a confirmed fault when the usual reply channel is unavailable. Use a short factual summary without credentials or private conversation. Do not use it for routine replies or progress. An unknown status may already have been delivered; do not retry.",
    parameters: { text: { type: "string", required: true, description: "Urgent issue and action needed, up to 400 characters" } }
  },
  no_reply: {
    description: "仅当最新主人来信确实无需回应时，向 Core 明确标记无需回复。不会发送 QQ 消息，不能代替正常答复。",
    parameters: {},
  },
  send_message: {
    description:
      "Send a real message to the owner. Receipt is separate from acceptance.",
    parameters: { text: str("Message text") },
  },
  send_image: {
    description:
      "向主人 QQ 私聊发送一张本地图片（聊天内直接预览）。仅允许白名单目录（实例工作区允许的目录，如 scratch/ 和 projects/）内的 png/jpg/jpeg/webp/gif 普通文件，单张不超过 20MB，拒绝符号链接和敏感文件。若返回 unknown 请勿重复发送。",
    parameters: {
      path: str("本地图片路径（绝对路径，或相对于工作区 dsh-clean 的相对路径）"),
    },
  },
  send_file: {
    description:
      "向主人 QQ 私聊发送本地文件。单文件直接发送，多文件自动打包为一个 zip 发送。仅允许白名单目录（实例工作区允许的目录，如 scratch/ 和 projects/）内的普通文件，合计不超过 100MB，拒绝符号链接、凭据与数据库文件。若返回 unknown 请勿重复发送。",
    parameters: {
      paths: {
        type: "array",
        required: true,
        items: { type: "string" },
        description: "1 个或多个文件路径（绝对路径，或相对于工作区 dsh-clean 的相对路径）",
      },
      bundleName: {
        type: "string",
        description: "多文件打包时的自定义 zip 文件名（可选，不含路径）",
      },
    },
  },
  memory_search: {
    description:
      "Search only when needed. Supply a query and one or more explicit regular categories; never automatic recall.",
    parameters: { query: str("Keywords or natural-language query"), categories: {type:"array",required:true,items:{type:"string",enum:["认识与判断","兴趣","黑话与名词解释","资料"]}} },
  },
  library_terms: {
    description: "Explicit jargon lookup in the Library terms category, separate from ordinary memory search. Supply 1-12 non-empty keywords, at most100 characters each. No automatic lookup.",
    parameters: {
      keywords: {type:"array",required:true,items:{type:"string"},description:"1-12 keywords, each1-100 characters"},
      limit: {type:"integer",enum:Array.from({length:30},(_,index)=>index+1),default:8,description:"Result limit1-30; default8"},
      shallow: {type:"boolean",default:true,description:"Use shallow terms lookup; defaulttrue"},
    },
  },
  library_query: {
    description:
      "Read-only Library catalogue by actual category/subcategory/status and paired ISO dates, or a separate text search using query alone. Do not combine query with catalogue filters or offset. External sourceRef filtering is unsupported. No SQL.",
    parameters: {
      query: { type: "string", description: "Separate bounded text search; omit category/subcategory/status/date filters and offset" },
      offset: { type: "integer", description: "Catalogue pagination offset; not supported for text search" },
      kind: { type: "string", description: "Legacy local or memory/diary mapping; prefer actual category/subcategory" },
      sourceRef: { type: "string", description: "Development backend filter only; unsupported by the external Library SDK" },
      limit: { type: "integer" },
      category: { type: "string", enum: ["事实与经历", "认识与判断", "兴趣", "黑话与名词解释", "资料"] },
      subcategory: { type: "string", description: "Actual subcategory name returned by the Library, for example SOP" },
      status: { type: "string", enum: ["有效", "作废", "待删除"], description: "Visibility still depends on verified host identity" },
      date_start: { type: "string", description: "Full ISO calendar date YYYY-MM-DD; supply together with date_end" },
      date_end: { type: "string", description: "Full ISO calendar date YYYY-MM-DD; supply together with date_start" },
    },
  },
  library_read: {
    description:
      "Read the current full body, provenance and available version metadata by returned item ID. Version metadata does not include historical full bodies.",
    parameters: { itemId: str("Library item ID returned by search or query") },
  },
  history_read: {
    description: "Read an original raw message by the exact opaque recordId returned by the Library. Do not infer ID prefixes or substitute an item ID.",
    parameters: { recordId: str("Opaque Library original-message record ID") },
  },
  history_query: {
    description: "Read original history with sources and real timestamps.",
    parameters: {
      query: { type: "string" },
      messageId: { type: "string" },
      sessionId: { type: "string" },
      from: { type: "string" },
      to: { type: "string" },
      limit: { type: "integer" },
    },
  },
  todo_record: {
    description: "Record a todo with source message IDs.",
    parameters: {
      title: str("Todo title"),
      body: str("Todo body"),
      sourceRefs: { type: "array", items: { type: "string" } },
    },
  },
  task_create: {
    description:
      "把目标明确的任务交给一个全新的独立工作会话。默认预计 30 分钟、思考等级 medium。预计时间到达时只提醒，不会自动中断。",
    parameters: {
      title: str("Task title"),
      objective: str("Task objective"),
      contextRefs: { type: "array", items: { type: "string" } },
      executor: { type: "string", enum: ["runtime"], description:"可省略，默认 runtime" },
      expectedMinutes: {type:"integer", description:"预计工作分钟数，可省略，默认 30"},
      reasoningEffort: {type:"string", enum:["none","low","medium","high"], description:"可省略，默认 medium"},
    },
  },
  task_artifact_write: {
    description: "Publish an immutable text document produced by this independent task. Returns a durable artifactRef and SHA256. Only work sessions may write.",
    parameters: {name:str("Artifact display name"),mediaType:{type:"string"},text:str("Complete artifact text")},
  },
  task_artifact_read: {
    description: "只接受 artifactRefs 产物列表中的 task-artifact: 引用；任务正文 task-result: 引用用 task_result_read。无产物时无需调用。可按 nextOffset 翻页。",
    parameters: {artifactRef:str("Exact task-artifact reference"),offset:{type:"integer"},limit:{type:"integer"}},
  },
  task_result_read: {
    description:
      "按任务编号或 task-result: 引用分页读取完整结果正文。优先使用已有预览，需要更多正文才读取；可按 nextOffset 翻页。默认 4096 字，最多 16000 字。产物预览截断时可用 artifactOffset 分页列出引用。",
    parameters: {
      taskId: str("Core task ID from a task-result notification"),
      offset: { type: "integer" },
      limit: { type: "integer" },
      artifactOffset: { type: "integer" },
    },
  },
  task_status: {
    description: "Read a Core task status.",
    parameters: { taskId: str("Core task ID") },
  },
};
