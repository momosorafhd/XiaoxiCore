"""Versioned, editable non-tool prompt presentation. Rendering never queries memory.

Tool schemas remain runtime-owned; non-tool output instructions are editable. Raw facts are passed
in by the caller; this module does not retrieve Library records or execute code.
"""
import json
import re
import string
from .store import encode, decode
from .injection_upgrades import OLD_DEFAULTS, signature
from .memory_sop import MEMORY_SOP, DREAM_SOP

KINDS = {'daily', 'think', 'work', 'idle', 'dream'}
PLACEMENTS = {'system', 'start', 'run'}
IDENTIFIER = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$')
MAX_BODY = 100000
LEGACY = {'daily.role': 'roleCard', 'daily.rules': 'rules'}
MODE_IDS={'mode.standard':'standard','mode.minimal':'minimal'}
MODE_ORIGINALS={'standard':'You are a coding agent powered by the {{model}} model.',
                'minimal':'You are a helpful software engineer assistant.'}
VARIABLES = set('itemId itemCategory itemSummary itemTags itemStatus needsReview diaryId diaryVersion diaryTitle diaryBody selfUnderstanding ownerUnderstanding stageSummariesVersion environment previousError runtime timezone sessionKind sender sentAt receivedAt channel text source messageId replyId replyText replySentAt attachments handoff selectedOriginals day objective contextRefs sourceMessages existingMemories priorHandoff rangeFrom rangeTo cutoffAt taskId taskTitle taskStatus taskSummary resultRef artifactRefs truncationNote wakeTitle wakeText dueAt eventText restartSummary restartDetails faultSummary faultDetails recoverySummary recoveryDetails title body sourceRefs itemVersion reference attachmentName attachmentType attachmentRef'.split())


AUTONOMY_VARIABLES = {
    "idle_tick": {"now": "now", "since_owner_contact": "sinceOwnerContact",
                  "unreplied_count": "unrepliedCount", "last_outbound_note": "lastOutboundNote"},
    "wakeup": {"created_by": "createdBy", "created_at": "createdAt", "due_at": "scheduledTime",
               "delay_note": "delayNote", "note": "note"},
}
VARIABLES.update(key for variables in AUTONOMY_VARIABLES.values() for key in variables)


def definition(identifier, name, body, placement, kinds, category, condition='always', order=0, literal=False):
    return dict(id=identifier, name=name, body=body, placement=placement, sessionKinds=kinds,
                category=category, condition=condition, order=order, enabled=True, literal=literal)


ALL = ['daily', 'work', 'idle', 'dream']
THINK_INSTRUCTIONS = '在主人划定的范围内，我全权统筹分析、分工和验收。主人说只讨论、先别做或已经接手，就停在那一步，不派人继续执行。\n\n涉及过去的约定、偏好和延续中的项目，按需翻图书馆。要知道眼前刚说了什么，先看近期会话。运行状态和执行结果看实际证据。\n\n简短核对可以自己做；需要持续排查、改动系统、写代码或跑项目时，用 task_create 交给 work，写清目标、限制和验收点。收回结果后核对关键证据，区分已完成、未证实和中断。值得复用的操作经验可以记到图书馆的资料里。\n\n想告诉主人的事，优先用 message_daily 交给日常对话。紧急且来不及转达、本轮也确实有直发工具时，才直接联系，注明已经发过。'
WORK_INSTRUCTIONS = '按授权范围完成目标。收尾用简短中文说清做了什么、拿什么验证、哪里还没确认，附必要的产物或证据位置。中断时留下能接续的断点。不要把整段日志或凭据写进结果。'
DAILY_REVIEW = '【闲时回看｜内部便签】\n\n趁刚才的语境还在，想想有没有一句约定、一个新认识，或一件还得回头确认的事，过会儿我可能就忘了。值得留下的记进图书馆。已经记过的就不用再写。\n\n刚才附带的相关记忆里，哪条确实帮到了我，或者老在不合适的时候冒出来，可以顺手标一下。没特别的感受就跳过，不用逐条打分。\n\n这会儿不用给主人发消息，也不用汇报。没什么要留的，就到这里。'
HANDOFF = '这一段先到这里。给下一段对话里的自己留张便签。写清主人最后想做什么、已经定了什么、哪里停下，以及接下来相处时该留意的气氛。主人叫停、接手或明确不想再提的事要留准。已完成的事情简短收口，猜测别写成事实。必要时保留几句关键原话。只输出便签正文，不发 QQ，不再做事。最多 8000 字。'
DEFAULTS = [
    definition('mode.standard','标准模式系统提示','', 'system', ALL, 'mode', 'mode_only', order=5, literal=True),
    definition('mode.minimal','极简模式系统提示','', 'system', ALL, 'mode', 'mode_only', order=5, literal=True),
    definition('native.compaction.instructions', 'DSH原生压缩生成说明', '压缩为可接续的交接，保留主人目标、最后的叫停或接手、已发内容、未确认结果、关键原话和断点。分清事实和猜测，合并旧交接并去掉失效信息。只输出正文，不调用工具或评价记忆。', 'system', ALL, 'format', 'format_only', order=910, literal=True),
    definition('native.compaction.checkpoint', 'DSH原生压缩交接说明', '这是压缩交接，结合当前会话职责继续处理。', 'system', ALL, 'format', 'format_only', order=920, literal=True),
    definition('dsh.system', 'DSH系统提示词（完整覆盖）', '这是助手的专用会话。角色身份、关系和表达方式依照本会话角色卡与规则；工作范围依照本会话任务说明。只使用实际开放的工具，依据真实结果和回执说明完成情况。', 'system', ALL, 'initial', order=0),
    definition('initial.intro', '系统初始介绍', '我是助手，按当前会话职责处理。只用实际开放的工具。', 'start', ALL, 'initial', order=10),
    definition('initial.environment', '运行环境介绍', '当前运行环境：{runtime}\n配置时区：{timezone}\n{environment}', 'start', ['daily', 'think', 'work', 'idle', 'dream'], 'initial', order=20),
    definition('initial.library_deferred', '图书馆暂缓说明', '图书馆暂时不可用，先照常处理，不声称查过或存过。', 'system', ['daily','think','work'], 'initial', 'library_deferred', 25),
    definition('daily.role', '角色卡', '', 'system', ['daily'], 'role', order=10, literal=True),
    definition('daily.rules', '日常规则', '', 'system', ['daily'], 'role', order=20, literal=True),
    definition('think.instructions', '思考对话说明', THINK_INSTRUCTIONS + '\n\n' + MEMORY_SOP, 'system', ['think'], 'role', order=100, literal=True),
    definition('memory.sop', '记忆记录与检索', MEMORY_SOP, 'system', ['daily', 'dream'], 'initial', order=27, literal=True),
    definition('daily.library', '开场记忆说明', '图书馆是我的长期记忆和资料库。聊天时遇到值得记住的事情，可以主动记录，写清时间、具体语境和适用范围，让以后的自己能独立看懂。\n\n大部分走默认就好，只有特别重要的事情才加加星标，不必给普通黑话和资料加星。自动召回可能不太完整，需要进一步回忆时可以主动查阅。', 'start', ['daily'], 'initial', order=26, literal=True),
    definition('daily.review', '闲时回看', DAILY_REVIEW, 'run', ['daily'], 'initial', order=27, literal=True),
    definition('daily.dispatch', '常规会话调度', '这是我和主人的私聊。要让主人看到文字，调用 send_message。普通输出不会发到 QQ。内部通知可以静默处理。发信和操作结果按实际回执说，没确认送达就别说已经收到。\n\n简单查询可以自己做。需要查服务器、改文件、多步调查或复杂统筹时，先简短告诉主人，再用 ask_think 交给认真思考的自己。带上主人的原意、已经确认的事实和限制，尤其是“先讨论”“不要执行”“已经接手”。等结论回来，结合最新对话决定怎么告诉主人，已发过的内容不用重复。' + ' 有明确约定时可用 wakeup_schedule、wakeup_list、wakeup_cancel 管理闹钟。', 'system', ['daily'], 'role', order=200, literal=True),
    definition('handoff.summary', '上次会话交接', '上一段的背景，以主人最新说法为准。\n{handoff}', 'start', ['daily'], 'handoff', 'handoff', 30),
    definition('handoff.originals', '保留原话呈现', '历史原话，仅供参考。\n{selectedOriginals}', 'start', ['daily'], 'handoff', 'originals', 40),
    definition('stage.summaries', '当前阶段认识', '过去形成的认识，以眼下的表达为准。\n自己：{selfUnderstanding}\n主人：{ownerUnderstanding}', 'start', ['daily', 'think'], 'initial', 'stage_summaries', 45),
    definition('message.owner', '主人消息正文', '发件人：{sender}\n时间：{sentAt}\n【回复主人消息需要调用 send_message 工具发送，而不是直接输出。无需打扰时可静默。日常聊天（不包括严肃、深度话题或汇报等情况）要简短不要像技术报告。】\n{text}', 'run', ['daily'], 'message', 'owner', 100),
    definition('message.provenance', '输入来源与接收时间', '来源：{channel}；接收时间：{receivedAt}', 'run', ALL, 'message', 'input', 110),
    definition('message.reply', '引用消息呈现', '回复消息 {replyId}（{replySentAt}）：\n「{replyText}」', 'run', ALL, 'message', 'reply', 120),
    definition('message.attachments', '附件呈现', '附件：\n{attachments}', 'run', ALL, 'message', 'attachments', 130),
    definition('maintenance.output', '整理与做梦输出格式', '只输出 JSON 对象，不包 Markdown。格式 {handoff:string,selectedOriginals?:string[],memories:[{id?:string,expectedVersion?:integer,category:string,title?:string,body:string,summary?:string,tags?:string[],aliases?:string[],needsReview?:boolean,sourceRefs?:string[],starred?:boolean,eventTime?:string,status?:"active"|"inactive"}],diary:{title?:string,body:string,sourceRefs?:string[]},stageSummaries?:{selfUnderstanding:string,ownerUnderstanding:string}}。', 'system', ['idle','dream'], 'maintenance', order=900, literal=True),
    definition('maintenance.instructions', '闲时交接说明', '这一段先到这里。给下一段对话里的自己留张便签。写清主人最后想做什么、已经定了什么、哪里停下，以及接下来相处时该留意的气氛。主人叫停、接手或明确不想再提的事要留准。已完成的事情简短收口，猜测别写成事实。必要时保留几句关键原话。只输出便签正文，不发 QQ，不再做事。最多 8000 字。', 'start', ['idle'], 'maintenance', order=100),
    definition('dream.instructions', '做梦与日记说明', '主人大概率已经睡了，现在是我安静回顾的时间。日记归到 {day}，回顾范围以本批起止位置为准，可以跨过午夜。\n\n1. 用 dream_read_dialogue 分页读完本批原话，直到没有下一页。分清主人说的话、我实际发出的话和内部通知。\n2. 有事情看不懂时，按需查本批任务结论和相关证据。主人接手、叫停或交代不要重试的，保留最后的决定。睡眠期间只整理，不接着执行。\n3. 用 library_list 翻一页旧记忆目录。需要时用 library_search 检索、library_read 读正文。想多看可以继续，没有值得改的就放下。目录进度由程序保存。\n4. 值得以后再想起的事，写到离开上下文也看得懂。一次经历保留当时的情境，不推成长期偏好。记不清时间和出处就留空。自己的印象按当时的把握写。旧认识变了可以修订，真实发生过的事保留。未确认的事项写明当前进度。\n5. 写一篇给自己的日记，留下有意思的事和真实感受，多少随内容。对自己或主人的理解有实质变化时，再更新阶段认识。\n6. 留给下一段日常对话一张短便签，带上未完的事、最新约定和当时的气氛。输出按本轮规定的格式。', 'start', ['dream'], 'maintenance', order=100),
    definition('dream.stage_summaries', '回顾阶段总结说明与当前内容', '阶段认识 v{stageSummariesVersion}。无变化省略，更新时提交两份完整非空正文。\n自己：{selfUnderstanding}\n主人：{ownerUnderstanding}', 'start', ['dream'], 'maintenance', order=105),
    definition('dream.recording_contract', '图书馆回顾写入说明', DREAM_SOP, 'system', ['dream'], 'maintenance', order=106),
    definition('maintenance.materials', '整理固定范围材料', '本批记录 {rangeFrom} 至 {rangeTo}，截止 {cutoffAt}\n{priorHandoff}\n{sourceMessages}\n{existingMemories}', 'start', ['idle', 'dream'], 'maintenance', order=110),
    definition('dream.existing_diary', '本日已保存日记', '本日已保存日记（{diaryId}，版本 {diaryVersion}）：\n{diaryTitle}\n{diaryBody}', 'start', ['dream'], 'maintenance', 'existing_diary', 115),
    definition('maintenance.retry', '整理校验失败后修正', '上次输出校验未通过：\n{previousError}\n请在同一固定范围内修正，不扩大来源。', 'start', ['idle', 'dream'], 'maintenance', 'previous_error', 120),
    definition('work.instructions', '独立工作说明', '目标：{objective}\n背景与限制：{contextRefs}\n\n按授权范围完成目标。收尾用简短中文说清做了什么、拿什么验证、哪里还没确认，附必要的产物或证据位置。中断时留下能接续的断点。不要把整段日志或凭据写进结果。', 'start', ['work'], 'work', order=100),
    definition('event.task_result', '工作结果回报', '工作结果：{taskTitle}（{taskId}）\n状态：{taskStatus}\n{taskSummary}\n完整正文用 task_result_read：{resultRef}\n产物（有引用才用 task_artifact_read）：\n{artifactRefs}\n{truncationNote}', 'run', ['think'], 'event', 'task_result', 100),
    definition('event.wake', '提醒与唤醒', '系统提醒：{wakeTitle}\n{wakeText}\n计划时间：{dueAt}', 'run', ['daily'], 'event', 'wake', 100),
    definition('event.idle_tick', '闲时便签', '【闲时便签｜{now}｜距主人上次联系已过 {since_owner_contact}，期间有 {unreplied_count} 条消息没回{last_outbound_note}】\n\n先想想有没有想找主人聊聊、或者值得告诉他的事。看看现在的时间和他还没回的消息，想想他是不是在忙或睡了。真想联系就用 message_daily 把想法交给日常对话。\n\n想接着琢磨刚才的话题、自己找点有意思的事做，或者歇一会儿都行。大一点的想法可以先弄清一小步，进度留在工作记录里。值得以后再用的认识和资料才进图书馆。\n\n主人有明确的定时约定再设闹钟，随手记下的念头不用催。', 'run', ['think'], 'event', 'idle_tick', 100),
    definition('event.wakeup', '自设定时唤醒',
               '你之前设定的定时提醒到点了。\n'
               '- 设定者：{created_by}（设于 {created_at}）\n'
               '- 计划时间：{due_at}{delay_note}\n'
               '- 备忘内容：{note}\n\n'
               '请结合当前情况和这份备忘自行决定接下来做什么（如果是给主人发消息，同样留意对方此刻是否在忙；思考对话需要联系主人时优先用 message_daily 交给常规会话组织表达）。',
               'run', ['daily', 'think'], 'event', 'wakeup', 100),
    definition('event.restart', '重启恢复通知', '服务已恢复：\n{restartSummary}\n{restartDetails}', 'run', ['daily'], 'event', 'restart', 100),
    definition('event.fault', '故障通知', '系统故障提示：\n{faultSummary}\n{faultDetails}', 'run', ['daily'], 'event', 'fault', 100),
    definition('event.recovery', '故障后恢复说明', '中断后先核对回执，勿自动重做。\n{recoverySummary}\n{recoveryDetails}', 'run', ['daily'], 'event', 'recovery', 100),
    definition('event.notice', '其他系统事件', '内部通知，可静默处理｜{sentAt}\n{eventText}', 'run', ['daily'], 'event', 'notice', 100),
    definition('format.sender.owner', '主人称呼呈现', '主人', 'run', ALL, 'format', 'format_only'),
    definition('format.original', '原话条目格式', '{sender}，{sentAt}（{source} / {messageId}）：\n{text}', 'start', ALL, 'format', 'format_only'),
    definition('format.attachment', '附件条目格式', '{attachmentName} {attachmentType} {attachmentRef}', 'run', ALL, 'format', 'format_only'),
    definition('format.memory', '既有记忆条目格式', '{title}\n{body}\n来源：{sourceRefs}\n版本：{itemVersion}', 'start', ['idle', 'dream'], 'format', 'format_only'),
    definition('format.memory_metadata', '整理条目分类与编号', '编号：{itemId}；分类：{itemCategory}；状态：{itemStatus}；待整理：{needsReview}\n标签：{itemTags}\n资料摘要：{itemSummary}', 'start', ['idle','dream'], 'format', 'format_only'),
    definition('format.reference', '引用与产物条目格式', '{reference}', 'run', ALL, 'format', 'format_only'),
    definition('event.truncation', '长结果预览说明', '本轮仅提供简要结果；完整内容保存在 {resultRef}，可按需继续读取。', 'run', ['think'], 'format', 'format_only'),
]
BY_ID = {item['id']: item for item in DEFAULTS}
BY_ID['message.provenance']['enabled'] = False
PLATFORM_ONLY = {'memory.sop', 'daily.library', 'daily.review', 'think.instructions', 'daily.dispatch', 'event.idle_tick', 'event.wakeup'}


class Injections:
    default_items = [item for item in DEFAULTS if item['id'] not in PLATFORM_ONLY]

    def __init__(self, core):
        self.core, self.store = core, core.store
        self.clock = getattr(core, 'clock', lambda: 0)
        self.store.execute('''CREATE TABLE IF NOT EXISTS injection_templates(
            id TEXT PRIMARY KEY,name TEXT NOT NULL,body TEXT NOT NULL,enabled INTEGER NOT NULL,
            sort_order INTEGER NOT NULL,session_kinds TEXT NOT NULL,placement TEXT NOT NULL,
            version INTEGER NOT NULL,updated REAL NOT NULL)''')
        self.store.execute('''CREATE TABLE IF NOT EXISTS injection_versions(
            id TEXT NOT NULL,version INTEGER NOT NULL,snapshot TEXT NOT NULL,updated REAL NOT NULL,
            PRIMARY KEY(id,version))''')
        config = self._config()
        with self.store.tx():
            for item in self.default_items:
                row = self.store.one('SELECT * FROM injection_templates WHERE id=?', (item['id'],))
                if row:
                    if row['version'] == 1 and item['id'] in OLD_DEFAULTS:
                        current = self._item(row)
                        if signature(current) in OLD_DEFAULTS[item['id']] and signature(current) != signature(item):
                            self._save(item, 2)
                    continue
                saved = dict(item)
                if item['id'] in LEGACY:
                    saved['body'] = config.get(LEGACY[item['id']], '')
                self._save(saved, 1)

    def _config(self):
        method = getattr(self.core, 'configuration', None)
        return method()['config'] if method else getattr(self.core, 'config', {})

    def _item(self, row):
        default = BY_ID.get(row['id'], {})
        literal = bool(default.get('literal'))
        variables = [] if literal else sorted({field for _, field, _, _ in string.Formatter().parse(row['body']) if field})
        return {'id': row['id'], 'name': row['name'], 'body': row['body'], 'template': row['body'],
                'enabled': bool(row['enabled']), 'order': row['sort_order'],
                'sessionKinds': decode(row['session_kinds']), 'placement': row['placement'],
                'version': row['version'], 'updatedAt': row['updated'],
                'effectScope': 'next_delivery' if row['placement'] == 'run' else 'new_session',
                'category': default.get('category', 'custom'), 'literal': literal,
                'configKey': LEGACY.get(row['id']), 'variables': variables,
                'availableVariables': sorted(VARIABLES),
                'group':'agent-mode' if row['id'] in MODE_IDS else 'common',
                'agentPreset':MODE_IDS.get(row['id']),
                'source':'core.configurable-agent-mode' if row['id'] in MODE_IDS else ('core.injection-default' if default else 'core.custom-injection'),
                'originalBody':MODE_ORIGINALS[MODE_IDS[row['id']]] if row['id'] in MODE_IDS else default.get('body',''),
                'originalSource':('DSH '+MODE_IDS[row['id']]+' preset reference') if row['id'] in MODE_IDS else ('Core packaged injection default' if default else None),
                'originalMetadataOnly':True}

    def list(self):
        return [self._item(row) for row in self.store.all('SELECT * FROM injection_templates ORDER BY sort_order,id')]

    def get(self, identifier):
        row = self.store.one('SELECT * FROM injection_templates WHERE id=?', (identifier,))
        if not row:
            raise ValueError('注入项不存在')
        return self._item(row)

    def history(self, identifier):
        self.get(identifier)
        return [decode(row['snapshot']) for row in self.store.all('SELECT snapshot FROM injection_versions WHERE id=? ORDER BY version DESC', (identifier,))]

    def _save(self, item, version):
        now = self.clock()
        self.store.execute('''INSERT INTO injection_templates VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,body=excluded.body,enabled=excluded.enabled,
            sort_order=excluded.sort_order,session_kinds=excluded.session_kinds,placement=excluded.placement,
            version=excluded.version,updated=excluded.updated''',
            (item['id'], item['name'], item['body'], int(item['enabled']), item['order'],
             encode(item['sessionKinds']), item['placement'], version, now))
        saved = self.get(item['id'])
        self.store.execute('INSERT INTO injection_versions VALUES(?,?,?,?)', (item['id'], version, encode(saved), now))
        return saved

    def set(self, data):
        if not isinstance(data, dict):
            raise ValueError('注入配置必须为对象')
        allowed = {'id', 'name', 'body', 'template', 'enabled', 'order', 'sessionKinds', 'placement', 'expectedVersion'}
        if set(data) - allowed:
            raise ValueError('未知注入配置字段')
        identifier = data.get('id')
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            raise ValueError('注入 ID 无效')
        if 'body' in data and 'template' in data and data['body'] != data['template']:
            raise ValueError('body 与 template 不一致')
        with self.store.tx():
            row = self.store.one('SELECT * FROM injection_templates WHERE id=?', (identifier,))
            old = self._item(row) if row else None
            expected = data.get('expectedVersion')
            if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected != (old['version'] if old else 0)):
                raise ValueError('注入版本冲突，请重新读取')
            item = dict(old or {'id': identifier, 'name': identifier, 'body': '', 'enabled': True,
                                'order': 1000, 'sessionKinds': ['daily'], 'placement': 'run'})
            for key in ('name', 'enabled', 'order', 'sessionKinds', 'placement'):
                if key in data:
                    item[key] = data[key]
            if 'body' in data or 'template' in data:
                item['body'] = data.get('body', data.get('template'))
            self._validate(item)
            keys = ('name', 'body', 'enabled', 'order', 'sessionKinds', 'placement')
            changed = not old or any(old[key] != item[key] for key in keys)
            saved = self._save(item, (old['version'] if old else 0) + 1) if changed else old
            if identifier in LEGACY:
                saved = dict(saved, configPatch={LEGACY[identifier]: saved['body']})
            return saved

    @staticmethod
    def _validate(item):
        if not isinstance(item['name'], str) or not item['name'].strip() or len(item['name']) > 120:
            raise ValueError('注入名称必须为 1～120 字符')
        if not isinstance(item['body'], str) or len(item['body']) > MAX_BODY:
            raise ValueError('注入正文最多 100000 字符')
        item['body'].encode('utf-8')
        if not isinstance(item['enabled'], bool):
            raise ValueError('enabled 必须为布尔值')
        if isinstance(item['order'], bool) or not isinstance(item['order'], int) or not -1000000 <= item['order'] <= 1000000:
            raise ValueError('order 必须为 -1000000～1000000 整数')
        if not isinstance(item['sessionKinds'], list) or not item['sessionKinds'] or len(item['sessionKinds']) > len(KINDS) or any(not isinstance(kind, str) or kind not in KINDS for kind in item['sessionKinds']) or len(set(item['sessionKinds'])) != len(item['sessionKinds']):
            raise ValueError('sessionKinds 只支持不重复的 daily/think/work/idle/dream')
        if item['placement'] not in PLACEMENTS:
            raise ValueError('placement 必须为 system/start/run')
        if item['id'] in MODE_IDS and (item['placement']!='system' or set(item['sessionKinds'])!=set(ALL)):
            raise ValueError('模式提示必须保持system位置和全部会话类型；实际装配由agentPreset独立筛选')
        if BY_ID.get(item['id'], {}).get('literal'):
            return
        try:
            for _, field, spec, conversion in string.Formatter().parse(item['body']):
                if field is not None and (field not in VARIABLES or spec or conversion):
                    raise ValueError('只允许已登记的简单变量，不允许属性访问或格式表达式')
        except ValueError as error:
            raise ValueError('注入模板格式无效：' + str(error)) from None

    def sync_legacy(self, patch):
        """Root calls after a successful legacy config write; no Core callback."""
        if not isinstance(patch, dict):
            return
        for identifier, key in LEGACY.items():
            if key in patch:
                self.set({'id': identifier, 'body': patch[key]})

    @staticmethod
    def _utf8_safe(value):
        # Only the final model-facing projection is escaped. Original event JSON,
        # result references and hashes remain untouched in their owning stores.
        return value.encode('utf-8', errors='backslashreplace').decode('utf-8')

    @staticmethod
    def _natural(value):
        if value is None:
            return ''
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return '\n'.join(Injections._natural(item) for item in value)
        if isinstance(value, dict):
            return '\n'.join(str(key) + ': ' + Injections._natural(item) for key, item in value.items())
        return str(value)

    def _format(self, identifier, values, fallback='', snapshot=None, trace=None):
        item = snapshot[identifier] if snapshot is not None else self.get(identifier)
        if trace is not None:
            trace[identifier] = item['version']
        if not item['enabled']:
            return fallback
        return (item['body'] if item.get('literal') else item['body'].format_map({key: self._natural(values.get(key, '')) for key in VARIABLES})).strip()

    def _originals(self, records, snapshot=None, trace=None):
        format_item = lambda identifier, values, fallback='': self._format(identifier, values, fallback, snapshot, trace)
        result = []
        for record in records if isinstance(records, list) else []:
            if isinstance(record, str):
                result.append(record)
                continue
            if not isinstance(record, dict):
                continue
            sender = record.get('sender') or record.get('source', '')
            if sender == 'owner' and record.get('source', 'owner') == 'owner':
                sender = format_item('format.sender.owner', {}, 'owner')
            values = dict(sender=sender, sentAt=record.get('sentAt', record.get('sent_at', '')),
                          source=record.get('source', ''), messageId=record.get('id', record.get('messageId', '')), text=record.get('text', ''))
            result.append(format_item('format.original', values, values['text']))
        return '\n\n'.join(result)

    def _references(self, references, snapshot=None, trace=None):
        format_item = lambda identifier, values, fallback='': self._format(identifier, values, fallback, snapshot, trace)
        return '\n'.join(format_item('format.reference', {'reference': self._natural(ref)}, self._natural(ref))
                         for ref in references if ref is not None) if isinstance(references, list) else self._natural(references)

    def _values(self, kind, input, context, snapshot=None, trace=None):
        format_item = lambda identifier, values, fallback='': self._format(identifier, values, fallback, snapshot, trace)
        config = self._config()
        source = input.get('source', 'owner') if input else ''
        if input and source not in {'owner', 'task_result', 'system'}:
            raise ValueError('input.source 无效')
        text = input.get('text', '') if input else ''
        if not isinstance(text, str):
            raise ValueError('input.text 必须为字符串')
        if input and not isinstance(input.get('attachments', []), list):
            raise ValueError('input.attachments 必须为数组')
        event = input.get('event') if input else None
        if not isinstance(event, dict):
            event = {}
        if input and source != 'owner' and isinstance(text, str):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    event = dict(parsed, **event)
            except (ValueError, TypeError):
                pass
        if not input:
            case = ''
        elif source in {'owner', 'task_result'}:
            case = source
        else:
            case = str(event.get('eventType') or event.get('type') or input.get('eventType', 'notice'))
        case = {'proactive_wake': 'wake', 'restart_recovered': 'restart', 'service_restarted': 'restart', 'restart_complete': 'restart', 'restart_recovery': 'restart', 'service_fault': 'fault', 'input_recovery': 'recovery'}.get(case, case)
        if input and case not in {'owner', 'task_result', 'wake', 'restart', 'fault', 'recovery'} | AUTONOMY_VARIABLES.keys():
            case = 'notice'
        reply = input.get('replyTo') or {} if input else {}
        if not isinstance(reply, dict):
            raise ValueError('input.replyTo 必须为对象')
        values = {key: '' for key in VARIABLES}
        values.update({key: self._natural(value) for key, value in context.items() if key in VARIABLES})
        values.update(runtime=getattr(getattr(self.core, 'runtime', None), 'mode', ''), timezone=config.get('timezone', ''), sessionKind=kind,
                      sender=format_item('format.sender.owner', {}, 'owner') if source == 'owner' and input.get('sender', 'owner') == 'owner' else input.get('sender', '') if input else '',
                      source=source, text=text, sentAt=input.get('sentAt', '') if input else '',
                      receivedAt=input.get('receivedAt', '') if input else '', channel=input.get('channel', '') if input else '',
                      messageId=input.get('id', input.get('inputId', '')) if input else '',
                      replyId=reply.get('messageId', ''), replyText=reply.get('text', ''), replySentAt=reply.get('sentAt', ''))
        attachments = []
        for attachment in input.get('attachments', []) if input else []:
            if isinstance(attachment, str):
                attachments.append(attachment)
            elif isinstance(attachment, dict):
                attachments.append(format_item('format.attachment', {
                    'attachmentName': attachment.get('name', attachment.get('filename', '')),
                    'attachmentType': attachment.get('type', attachment.get('mimeType', '')),
                    'attachmentRef': attachment.get('ref', attachment.get('url', attachment.get('id', '')))}, self._natural(attachment)))
        if not values['environment']:
            values['environment'] = config.get('environmentDescription', '')
        summaries = context.get('currentStageSummaries', {})
        if not isinstance(summaries, dict):
            raise ValueError('currentStageSummaries 必须为对象')
        values.update(selfUnderstanding=summaries.get('selfUnderstanding', ''),
                      ownerUnderstanding=summaries.get('ownerUnderstanding', ''),
                      stageSummariesVersion=summaries.get('version', 0))
        values['attachments'] = '\n'.join(attachments)
        for key in ('selectedOriginals', 'sourceMessages'):
            values[key] = self._originals(context.get(key, []), snapshot, trace)
        values['contextRefs'] = self._references(context.get('contextRefs', []), snapshot, trace)
        memories = []
        for memory in context.get('existingMemories', []) if isinstance(context.get('existingMemories', []), list) else []:
            if isinstance(memory, dict):
                memory_values = dict(title=memory.get('title', ''), body=memory.get('body', ''),
                    sourceRefs=self._references(memory.get('sourceRefs', []), snapshot, trace), itemVersion=memory.get('version', ''),
                    itemId=memory.get('id', ''), itemCategory=memory.get('category', memory.get('kind', '')),
                    itemSummary=memory.get('summary', ''), itemTags=self._references(memory.get('tags', []), snapshot, trace),
                    itemStatus=memory.get('status', ''), needsReview=self._natural(memory.get('needsReview', '')))
                metadata = format_item('format.memory_metadata', memory_values)
                body = format_item('format.memory', memory_values, self._natural(memory))
                memories.append('\n'.join(part for part in (metadata, body) if part))
        values['existingMemories'] = '\n\n'.join(memories)
        diary = context.get('existingDiary') or {}
        if not isinstance(diary, dict):raise ValueError('existingDiary 必须为对象或空值')
        values.update(diaryId=diary.get('id', ''), diaryVersion=diary.get('version', ''),
                      diaryTitle=diary.get('title', ''), diaryBody=diary.get('body', ''))
        fixed = context.get('fixedRange', {})
        if isinstance(fixed, dict):
            values.update(rangeFrom=fixed.get('fromSeq', ''), rangeTo=fixed.get('toSeq', ''), cutoffAt=fixed.get('cutoffAt', ''))
        values.update(taskId=event.get('taskId', context.get('taskId', '')), taskTitle=event.get('title', event.get('taskTitle', context.get('taskTitle', ''))),
                      taskStatus=event.get('status', context.get('taskStatus', '')), taskSummary=event.get('summary', text if case == 'task_result' and not event else context.get('taskSummary', '')), resultRef=event.get('resultRef', ''),
                      artifactRefs=self._references(event.get('artifactRefs', []), snapshot, trace), wakeTitle=event.get('title', ''),
                      wakeText=event.get('text', text if case == 'wake' else ''), dueAt=event.get('dueAt', ''))
        if event.get('summaryTruncated') or event.get('artifactRefsTruncated'):
            values['truncationNote'] = format_item('event.truncation', values)
        details = self._natural(event.get('details', ''))
        for prefix in ('restart', 'fault', 'recovery'):
            values[prefix + 'Summary'] = context.get(prefix + 'Summary', event.get('summary', event.get('message', event.get('text', text if case == prefix else ''))))
            values[prefix + 'Details'] = context.get(prefix + 'Details', details)
        values['eventText'] = self._natural(event) if event else text
        values.update({variable: event.get(key, '') for variable, key in AUTONOMY_VARIABLES.get(case, {}).items()})
        raw = text if case == 'owner' or case in AUTONOMY_VARIABLES else event.get('summary', event.get('text', self._natural(event) if event else text))
        return values, case, raw

    def render_bundle(self, kind, input=None, context=None, agentPreset='standard'):
        if not isinstance(kind, str) or kind not in KINDS or (input is not None and not isinstance(input, dict)) or (context is not None and not isinstance(context, dict)):
            raise ValueError('kind/input/context 格式无效')
        if not isinstance(agentPreset,str) or agentPreset not in {'standard','minimal'}:raise ValueError('agentPreset只支持standard/minimal')
        context = dict(context or {})
        items = self.list()
        snapshot = {item['id']: item for item in items}
        format_versions = {}
        values, case, raw = self._values(kind, input, context, snapshot, format_versions)
        sections = []
        for item in items:
            if item['id'] in MODE_IDS and MODE_IDS[item['id']]!=agentPreset:continue
            if not item['enabled'] or kind not in item['sessionKinds']:
                continue
            condition = BY_ID.get(item['id'], {}).get('condition', 'always')
            include = condition in {'always','mode_only'} or condition == case and bool(input)
            include = include or condition=='library_deferred' and getattr(self.core,'library_mode',None)=='deferred'
            include = include or condition == 'handoff' and bool(values['handoff']) or condition == 'originals' and bool(values['selectedOriginals'])
            include = include or condition == 'stage_summaries' and bool(values['selfUnderstanding'] or values['ownerUnderstanding'])
            include = include or condition == 'existing_diary' and bool(values['diaryId'])
            include = include or condition == 'previous_error' and bool(values['previousError'])
            include = include or condition == 'input' and bool(input) or condition == 'reply' and bool(values['replyId']) or condition == 'attachments' and bool(values['attachments'])
            if not include:
                continue
            text = item['body'] if item['literal'] else item['body'].format_map({key: self._natural(values.get(key, '')) for key in VARIABLES})
            if text.strip():
                sections.append({key: item[key] for key in ('id', 'name', 'version', 'placement', 'effectScope')} | {'text': text, 'source': 'injection:' + item['id']})
        run = '\n\n'.join(item['text'] for item in sections if item['placement'] == 'run')
        # Original content is data, not a hidden instruction. Never silently drop
        # it when an operator disables a framing template or removes its slot.
        if input and raw and str(raw) not in run:
            sections.append({'id': 'runtime.data', 'name': '原始内容', 'version': 0, 'placement': 'run',
                             'effectScope': 'next_delivery', 'source': source if (source := input.get('source')) else 'owner', 'text': str(raw)})
        for section in sections:
            section['text'] = self._utf8_safe(section['text'])
        by_place = {placement: '\n\n'.join(item['text'] for item in sections if item['placement'] == placement) for placement in PLACEMENTS}
        native_compaction={purpose:self._format(identifier,values,snapshot=snapshot,trace=format_versions) for purpose,identifier in [('instruction','native.compaction.instructions'),('checkpoint','native.compaction.checkpoint')]}
        native_compaction['versions']={purpose:snapshot[identifier]['version'] for purpose,identifier in [('instruction','native.compaction.instructions'),('checkpoint','native.compaction.checkpoint')]}
        return {'nativeCompaction': native_compaction, 'kind': kind, 'promptSections': sections, 'versions': dict(format_versions, **{item['id']: item['version'] for item in sections}), 'formatVersions': format_versions,
                'systemText': by_place['system'], 'startText': by_place['start'], 'runText': by_place['run'],
                'presentationText': by_place['run'], 'compiledText': '\n\n'.join(by_place[p] for p in ('system', 'start', 'run') if by_place[p]),
                'automaticMemoryRecall': False}

    def preview(self, data=None):
        data = data or {}
        if not isinstance(data, dict):
            raise ValueError('preview 必须为对象')
        preset=data.get('agentPreset','standard')
        return dict(self.render_bundle(data.get('kind', 'daily'), data.get('input'), data.get('context'),agentPreset=preset),agentPreset=preset)
