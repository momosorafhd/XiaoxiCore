"""Core-facing adapter for the Bridge plugin loaded by the DSH host."""
from hmac import compare_digest
import json
import math
import os
import re
import time
import base64
import http.client
import ipaddress
import socket
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from xixi_core.platform.errors import PlatformError
from xixi_core.injections import THINK_INSTRUCTIONS, WORK_INSTRUCTIONS
from xixi_core.runtime import BridgeRuntime, MockRuntime

from .policy import PromptPolicy



def _detect_image_mime(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _download_image(url, maximum, deadline):
    # Validate and pin the actual connection address on every redirect. TLS still verifies the hostname.
    for _ in range(4):
        target = urlsplit(url)
        host = (target.hostname or "").lower()
        if (target.scheme not in {"https", "http"} or target.username is not None or target.password is not None
                or target.port not in (None, 443) or not host.endswith((".qq.com", ".qpic.cn", ".gtimg.cn", ".qq.com.cn"))):
            raise ValueError("非受信任的 QQ 图片地址")
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ip = addresses[0][4][0]
        address = ipaddress.ip_address(ip)
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise ValueError("不可访问此地址")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        conn = http.client.HTTPSConnection(host, timeout=min(10, remaining))
        conn._create_connection = lambda endpoint, timeout, source_address: socket.create_connection(
            (ip, 443), timeout, source_address)
        try:
            path = (target.path or "/") + ("?" + target.query if target.query else "")
            conn.request("GET", path, headers={"User-Agent": "XiaoxiCore/1.0"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.getheader("Location") or "")
                    continue
                if response.status != 200:
                    raise ValueError("图片下载失败")
                buf = bytearray()
                while len(buf) <= maximum:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    part = response.read1(min(65536, maximum + 1 - len(buf)))
                    if not part:
                        return bytes(buf)
                    buf.extend(part)
                raise ValueError("图片过大")
        finally:
            conn.close()
    raise ValueError("图片重定向次数过多")


def _extract_images(rows, limit=4, max_bytes=10 * 1024 * 1024):
    images, missing = [], []
    deadline = time.monotonic() + 25
    attachments = [a for row in rows for a in row.get("attachments", [])
                   if isinstance(a, dict) and a.get("type") == "image"]
    for number, att in enumerate(attachments, 1):
        data = att.get("data") or {}
        try:
            if number > limit or not isinstance(data, dict):
                raise ValueError()
            raw = _download_image(data.get("url") or data.get("file") or "", max_bytes, deadline)
            mime = _detect_image_mime(raw)
            if not mime or len(raw) > max_bytes:
                raise ValueError()
            images.append({"type": "image", "data": base64.b64encode(raw).decode("ascii"),
                           "mimeType": mime, "name": "image-" + str(number) + "." + mime.split("/")[1]})
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            missing.append(str(number))
    return images, missing


OPERATIONS = {
    "library_search": "search",
    "library_list": "list",
    "library_feedback": "feedback",
    "library_read": "get",
    "library_record": "record",
    "library_revise": "revise",
    "library_mark_delete": "mark_delete",
    "library_cancel_delete": "cancel_delete",
}
LIBRARY_WRITE_TOOLS = {"library_feedback", "library_record", "library_revise", "library_mark_delete", "library_cancel_delete"}
TASK_READ_TOOLS = ("task_status", "task_result_read", "task_artifact_read")
EMERGENCY_TOOL = "notify_emergency"
MEDIA_TOOLS = ("send_image", "send_file")
OUTBOUND_TOOLS = ("send_message", *MEDIA_TOOLS)
AUTONOMY_TOOLS = ("wakeup_schedule", "wakeup_list", "wakeup_cancel")
TASK_DAILY_TOOLS = ("no_reply", "send_message", *MEDIA_TOOLS, "ask_think", EMERGENCY_TOOL, *AUTONOMY_TOOLS)
TASK_THINK_TOOLS = ("send_message", *MEDIA_TOOLS, "message_daily", "task_create", "task_cancel", "task_list",
                    "session_list", "session_read", *TASK_READ_TOOLS, EMERGENCY_TOOL, *AUTONOMY_TOOLS)
DREAM_TOOLS = ("dream_read_dialogue", "task_result_read", "task_artifact_read")
PRIVATE_TOOLS = ("system_inspect",)
TASK_WORK_TOOLS = (*TASK_READ_TOOLS, "task_artifact_write", *MEDIA_TOOLS, EMERGENCY_TOOL)
KINDS = {"review", "chat", "startup_unread", "handoff", "dream", "think"}
SESSION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,180}$")


class DshService:
    def __init__(self, runtime, mode, token, context, timeout, agent_preset="standard"):
        self.runtime = runtime
        self.mode = mode
        self._token = token
        self.context = context
        self.timeout = timeout
        self.agent_preset = agent_preset
        self.require_owner_reply = getattr(context, "config", {}).get("requireOwnerReply", False)
        self.poll_interval = 0.2
        self.policy = PromptPolicy(context.data_dir / "prompt-policy.json", self.capabilities)
        self.last_attachment_warning = None

    def _request(self, path, body=None, *, budget=None):
        try:
            timeout = min(60, self.timeout) if path.endswith(("/deliver", "/steer")) else 20 if path.endswith("/cancel") else 2
            return self.runtime.request(path, body, timeout=min(timeout, budget) if budget is not None else timeout)
        except HTTPError as exc:
            with exc:
                try:
                    error = json.load(exc).get("error", {})
                except ValueError:
                    error = {}
            if isinstance(error, dict):
                code = error.get("code")
                detail = error.get("message", "")
                if code == "BRIDGE_ERROR" and re.fullmatch(r"SESSION_HAS_UNSETTLED_INPUT [A-Za-z0-9_.:-]+ [A-Za-z0-9_.:-]+", str(detail)):
                    code = detail
                elif code == "BRIDGE_ERROR" and re.fullmatch(r"[A-Z0-9_]+", str(detail)):
                    code = detail
            else:
                code = error
            raise PlatformError("dsh_request_failed", f"DSH 桥拒绝请求（{code or exc.code}）", 502) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise PlatformError("dsh_unreachable", "DSH 桥连接失败或未返回有效结果", 503) from exc

    def health(self):
        return self.runtime.health() if self.mode == "mock" else self._request("/health")

    def startup_health(self, seconds=15):
        if self.mode == "mock":
            return self.health()
        deadline = time.monotonic() + seconds
        while True:
            try:
                return self._request("/health", budget=max(.001, deadline - time.monotonic()))
            except PlatformError as exc:
                cause = exc.__cause__
                if isinstance(cause, URLError):
                    cause = cause.reason
                remaining = deadline - time.monotonic()
                if (exc.code != "dsh_unreachable" or not isinstance(cause, (ConnectionError, TimeoutError))
                        or remaining <= .5):
                    raise
                time.sleep(.5)

    def capabilities(self):
        if self.mode == "mock":
            return {"version": 1, "hostCapabilities": {}, "catalog": {}, "mock": True}
        try:
            return self._request("/prompt-policy/capabilities")
        except PlatformError:
            return {"version": 1, "hostCapabilities": {}, "catalog": {}, "unavailable": True}

    def model_catalog(self):
        return self.runtime.model_catalog() if self.mode == "mock" else self._request("/models")

    def _optional_service(self, name):
        try:
            return self.context.services.get(name)
        except PlatformError as exc:
            if exc.code != "service_unavailable":
                raise
            return None

    def _session_state(self, session):
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            raise ValueError("DSH 会话编号无效")
        return self.runtime.state(session) if self.mode == "mock" else self._request(f"/sessions/{session}/state")

    def session_usage(self, session):
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            raise ValueError("DSH 会话编号无效")
        usage = self.runtime.usage(session) if self.mode == "mock" else self._request(f"/sessions/{session}/usage")
        if not isinstance(usage, dict):
            return None
        used, window = usage.get("usedTokens"), usage.get("contextWindow")
        valid = (isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used) and used >= 0
                 and isinstance(window, (int, float)) and not isinstance(window, bool) and math.isfinite(window) and window > 0)
        return dict(usage, ratio=(used / window) if valid else None)

    def open_session(self, current=None, *, kind="daily", context=None):
        if current is not None:
            self._session_state(current)
            return current
        if kind not in {"daily", "idle", "dream", "work", "think"}:
            raise ValueError("不支持的 DSH 会话用途")
        session = "platform-" + uuid4().hex
        self._create_session(self._session_specification(session, kind, context))
        return session

    def _session_specification(self, session, kind, context):
        models = self._optional_service("model_settings")
        model_fields = models.session_fields(kind) if models else {}
        preset = model_fields.get("agentPreset", self.agent_preset)
        specification = {"id": session, "kind": kind, "agentPreset": preset, "toolScopes": [],
                         "platformLibraryTools": True, **model_fields, **self.policy.session_fields()}
        effort = (context or {}).get("reasoningEffort") if kind == "work" else None
        default_effort = {"daily": "low", "think": "high", "work": "medium"}.get(kind)
        if default_effort:
            options = specification.setdefault("modelOptions", {})
            if effort or not options.get("reasoningEffort"):
                specification["preferredReasoningEffort"] = effort or default_effort
                if effort:
                    options.pop("reasoningEffort", None)
        persona = self._optional_service("persona")
        if persona:
            sections = persona.session_sections(kind, agent_preset=preset, context=context, runtime=self.mode)
            minimal = specification["promptPolicy"]["minimal"]
            if preset == "minimal" and minimal["mode"] == "inherit" and any(s["placement"] == "system" for s in sections):
                raise PlatformError("minimal_persona_conflict", "角色卡包含系统提示。请在原生提示页将精简模式设为覆盖，或在模型设置选择标准模式。", 409)
            if not self._optional_service("library"):
                sections = [s for s in sections if s["id"] != "daily.library"]
            specification["promptSections"] = sections
        elif kind == "think":
            specification["promptSections"] = [
                {"id": "think.instructions", "version": 1, "placement": "system", "text": THINK_INSTRUCTIONS},
            ]
        return specification

    def _create_session(self, specification):
        if self.mode == "mock":
            self.runtime.create(specification)
        else:
            self._request("/sessions", specification)

    def freeze_work(self, task_id, work):
        specification = self._session_specification("work-" + task_id, "work", work)
        persona = self._optional_service("persona")
        run_text = persona.run_text("work", [], agent_preset=specification["agentPreset"], context=work,
                                    runtime=self.mode) if persona else ""
        already_rendered = "\n".join([run_text, *(section["text"] for section in specification.get("promptSections", []))])
        original = ["工作：" + work["title"]]
        if WORK_INSTRUCTIONS not in already_rendered:
            original.append(WORK_INSTRUCTIONS)
        if work["objective"] not in already_rendered:
            original.append("目标：\n" + work["objective"])
        refs = [ref for ref in work["contextRefs"] if ref not in already_rendered]
        if refs:
            original.append("上下文引用：\n" + "\n".join(refs))
        return {"specification": specification, "text": "\n\n".join(part for part in (
            "\n".join(original), run_text,
        ) if part)}

    def run_background_work(self, frozen, *, cancel_event):
        self._check_cancel(cancel_event)
        specification = frozen["specification"]
        self._create_session(specification)
        self._check_cancel(cancel_event)
        presentation = "\n\n".join(part for part in (frozen["text"], self._library_notice("work")) if part)
        tools = self._assistant_tools("work")
        result = self._deliver_turn(specification["id"], {
            "inputId": "input-" + specification["id"], "text": frozen["text"], "presentationText": presentation,
            "libraryTools": self._library_tools("work"), "assistantTools": tools,
        }, cancel_event, timed=False)
        return result

    def remind_work(self, session, notice_id, text):
        if self.mode != "mock":
            self._request(f"/sessions/{session}/work-notice", {
                "inputId": "input-" + session, "noticeId": notice_id, "text": text,
            })

    def _library_notice(self, kind):
        persona = self._optional_service("persona")
        if persona and self._optional_service("library") is None:
            return persona.library_unavailable_text(kind)
        return ""

    def _assistant_tools(self, kind, owner=None):
        if self.mode == "mock" or self._optional_service("assistant") is None:
            return []
        if kind == "work":
            return list(TASK_WORK_TOOLS)
        if kind == "dream":
            return list(DREAM_TOOLS) + list(PRIVATE_TOOLS)
        if kind == "review":
            return list(PRIVATE_TOOLS)
        if kind == "think":
            tools = TASK_THINK_TOOLS
        elif kind in {"chat", "startup_unread"}:
            tools = TASK_DAILY_TOOLS if owner and self.require_owner_reply else tuple(t for t in TASK_DAILY_TOOLS if t != "no_reply")
        else:
            return []
        autonomy = self._optional_service("autonomy") is not None
        return [tool for tool in tools if autonomy or tool not in AUTONOMY_TOOLS] + list(PRIVATE_TOOLS)

    @staticmethod
    def _check_cancel(cancel_event, *, before_submit=False):
        if cancel_event is not None and cancel_event.is_set():
            if before_submit:
                raise PlatformError("dsh_interrupted_before_submit", "尚未提交至 DSH 即被中断", 409)
            raise PlatformError("dsh_interrupted", "DSH 执行已中断", 409)

    def _warn_attachment(self, warning):
        self.last_attachment_warning = warning
        assistant = self._optional_service("assistant")
        if assistant:
            assistant.attachment_warning(warning)

    def _library_tools(self, kind):
        if self.mode == "mock":
            return []
        try:
            self.context.services.get("library")
        except PlatformError:
            return []
        return [tool for tool in OPERATIONS if kind in {"review", "chat", "startup_unread", "think"} or tool not in LIBRARY_WRITE_TOOLS]

    @staticmethod
    def _internal_presentation(row):
        event = row.get("event", {})
        if event.get("eventType") == "task_result":
            refs = event.get("artifactRefs", [])
            return "\n".join([
                f"工作回交：{event['title']}（{event['taskId']}），状态 {event['status']}。",
                row["text"],
                "完整正文：" + event["resultRef"],
                "产物：" + ("、".join(refs) if refs else "无"),
            ])
        if event.get("eventType") == "internal":
            if event.get("from") == "think":
                return ("[认真思考状态的我递来的思路与建议｜要回复主人时，结合当下语境组织成自然的话再发]\n"
                        + row["text"])
            return "[平时状态的我递来的想法与建议]\n" + row["text"]
        return row["text"]

    def execute(self, session, messages, *, kind="chat", prompt="", context=None, cancel_event=None):
        if session is None:
            raise ValueError("DSH 执行需要已打开的会话")
        state = self._session_state(session)
        if (not isinstance(kind, str) or kind not in KINDS or not isinstance(messages, (list, tuple))
                or not isinstance(prompt, str) or context is not None and not isinstance(context, dict)):
            raise ValueError("DSH 执行参数无效")
        delivery_context = dict(context or {})
        steer_pending = delivery_context.pop("_steer_pending", None)
        self._check_cancel(cancel_event, before_submit=True)
        envelope = self._turn_envelope(state, messages, kind, prompt, delivery_context)
        self._check_cancel(cancel_event, before_submit=True)
        result = self._deliver_turn(session, envelope, cancel_event, timed=kind != "think",
                                    interrupt_admission=kind in {"chat", "startup_unread", "review"},
                                    on_running=(lambda: steer_pending(
                                        lambda rows, context: self._steer(session, envelope["inputId"], state, rows, context)
                                    )) if steer_pending else None)
        if self.mode == "mock" and kind == "handoff":
            return "[mock 演示] 会话交接摘要"
        if self.mode == "mock" and kind == "dream":
            page = {"offset": 0, "charOffset": 0}
            while page:
                page = self.context.services.get("assistant").read_dream_dialogue(session, page["offset"], page["charOffset"])["next"]
            return json.dumps({"memories": [], "diary": {"title": "mock 日记", "body": result},
                               "handoff": "模拟做梦交接"}, ensure_ascii=False)
        return result

    def _turn_envelope(self, state, messages, kind, prompt, delivery_context, *, steer_ticket=None):
        rows = [{key: message[key] for key in ("id", "channel", "peer", "time", "text", "attachments", "receivedAt", "replyTo", "source", "event", "sender")
                 if key in message} for message in messages]
        raw_text = "\n".join(row["text"] for row in rows)
        delivery_id = delivery_context.pop("_deliveryId", None)
        context = dict(delivery_context)
        recovery = delivery_context.pop("inputRecoveryText", "")
        think_outbound = delivery_context.pop("thinkOutboundText", "")
        persona = self._optional_service("persona")
        session_kind = state.get("kind", {"handoff": "idle", "dream": "dream"}.get(kind, "daily"))
        preset = state.get("agentPreset", self.agent_preset)
        if persona:
            maintenance = kind in {"handoff", "dream"}
            # Persona templates own these values across system, opening and turn placements.
            # Only operational metadata outside those templates accompanies the rendered text.
            template_inputs = ("handoff", "selectedOriginals", "sourceMessages", "existingMemories", "existingDiary",
                               "fixedRange", "priorHandoff", "day", "currentStageSummaries")
            for key in template_inputs:
                delivery_context.pop(key, None)
            rendered_rows = [row for row in rows if row.get("event", {}).get("eventType") != "internal"]
            rendered = persona.run_text(session_kind, [] if maintenance else rendered_rows, agent_preset=preset,
                                        context=context, runtime=self.mode)
            parts = [json.dumps({"kind": kind}) if maintenance else "", prompt, json.dumps(delivery_context, ensure_ascii=False, allow_nan=False) if delivery_context else "", rendered]
            presentation = "\n\n".join(part for part in parts if part)
        else:
            presentation = json.dumps({"kind": kind, "prompt": prompt, "context": delivery_context, "messages": rows},
                                      ensure_ascii=False, allow_nan=False)
        if kind == "think":
            has_autonomy_event = any(row.get("event", {}).get("eventType") in {"idle_tick", "wakeup"} for row in rows)
            presentation = "\n\n".join(part for part in (
                presentation if has_autonomy_event else "",
                *(self._internal_presentation(row) for row in rows),
                self._library_notice("think"),
                "【思考对话职责提醒】\n"
                "此对话负责统筹、决策、分工和验收。需要考虑系统整体的响应能力，简单任务可以自主完成，"
                "复杂任务或独立任务请积极分工给子代理或通过 task_create 转交给工作对话。",
            ) if part)
        if kind in {"chat", "startup_unread"}:
            internal = (self._internal_presentation(row) for row in rows if row.get("event", {}).get("eventType") == "internal")
            presentation = "\n\n".join(part for part in (
                think_outbound, presentation, *internal, recovery, self._library_notice("daily"),
            ) if part)
        owner = next((row for row in reversed(rows) if row.get("source", "owner") == "owner"), None)
        recall_session = f"{state.get('id')}:{state.get('generation', 0)}"
        if kind == "review":
            library = self._optional_service("library")
            refs = library.review_references(recall_session) if library and state.get("id") else ""
            presentation = "\n\n".join(filter(None, (prompt, refs, self._library_notice("daily"))))
        if owner and kind in {"chat", "startup_unread"} and session_kind == "daily" and state.get("id"):
            try:
                library = self._optional_service("library")
                if library:
                    query = "\n".join(r["text"] for r in rows if r.get("source", "owner") == "owner")
                    memory = library.recall(query, recall_session, owner["id"], **({"pending": steer_ticket} if steer_ticket else {}))
                    if memory:
                        presentation += "\n\n" + memory
            except Exception:
                # Memory is best effort. Never replay or block the owner's message.
                pass
        images, missing = _extract_images(rows) if kind in {"chat", "startup_unread"} else ([], [])
        if missing:
            warning = "第 " + "、".join(missing[:20]) + " 张等共 " + str(len(missing)) + " 张图片未送达。请告知主人，继续处理可读内容。"
            self._warn_attachment(warning)
            presentation += "\n\n" + warning
        assistant_tools = self._assistant_tools(kind, owner)
        if "no_reply" in assistant_tools:
            presentation += ("\n\n【系统】主人来信必须用 send_message 或发送图片、文件实际回复，直接输出主人看不到。连续来信可以合并回复。确实无需回复时调用 no_reply 告知 Core。"
                             "闲聊简短自然，别写成技术报告。严肃话题、深入讨论和汇报可按需展开。")
        elif owner and kind in {"chat", "startup_unread"} and persona and "send_message" not in rendered:
            presentation += ("\n\n【系统】回复主人须用 send_message，直接输出主人看不到。无需打扰时可静默。"
                             "闲聊简短自然，别写成技术报告。严肃话题、深入讨论和汇报可按需展开。")
        envelope = {"inputId": delivery_id or "input-" + uuid4().hex, "text": raw_text, "presentationText": presentation,
                    "libraryTools": self._library_tools(kind), **({"images": images} if images else {})}
        if any(row.get("event", {}).get("eventType") == "idle_tick" for row in rows):
            assistant_tools = [t for t in assistant_tools if t not in OUTBOUND_TOOLS]
        if assistant_tools:
            envelope["assistantTools"] = assistant_tools
            origin_row = owner or (rows[-1] if rows and "channel" in rows[-1] and "peer" in rows[-1] else None)
            if origin_row is not None:
                envelope["assistantOrigin"] = {"channel": origin_row["channel"], "peer": origin_row["peer"]}
        if images and len(json.dumps(envelope).encode()) > 60 * 1024 * 1024:
            envelope.pop("images")
            self._warn_attachment("本轮图片总量过大，未送达。请告知主人并继续处理文字。")
            envelope["presentationText"] += "\n\n" + self.last_attachment_warning
        return envelope

    def _steer(self, session, parent_input, state, rows, context):
        ticket = uuid4().hex
        envelope = self._turn_envelope(state, rows, "chat", "", context, steer_ticket=ticket)
        envelope["requireReply"] = "no_reply" in envelope.get("assistantTools", ())
        for key in ("assistantTools", "libraryTools"):
            envelope.pop(key, None)
        path = f"/sessions/{session}/steer"
        try:
            result = self._request(path, dict(envelope, parentInputId=parent_input))
        except PlatformError:
            result = self._request(f"{path}/{envelope['inputId']}")
        warning = result.get("attachmentWarning")
        if warning:
            self._warn_attachment(warning)
        status = result.get("status", "unknown")
        try:
            library = self._optional_service("library")
            if library:
                library.settle_steer(ticket, status == "accepted")
        except Exception:
            # Failure to update recall metadata must not change delivery status.
            pass
        return status

    def _deliver_turn(self, session, envelope, cancel_event, *, timed=True, interrupt_admission=False, on_running=None):
        if self.mode == "mock":
            return self.runtime.deliver(session, envelope)["text"]
        input_id = envelope["inputId"]
        base = f"/sessions/{session}"
        status_path = f"{base}/inputs/{input_id}"
        deadline = time.monotonic() + self.timeout if timed else None
        cancel = {"inputId": input_id, "keepInbox": False}

        def admit():
            try:
                return self._request(base + "/deliver", envelope)
            except PlatformError as exc:
                if exc.code != "dsh_unreachable":
                    raise
                # Admission can finish after the HTTP response times out. Never deliver twice.
                return self._request(status_path)

        def interrupt():
            outcome = self._request(base + "/cancel", cancel)
            self._check_cancel(cancel_event, before_submit=outcome.get("beforeSubmission", False))
            raise PlatformError("dsh_interrupted", "已请求中断 DSH 本轮", 409)

        self._check_cancel(cancel_event, before_submit=True)
        if interrupt_admission and cancel_event is not None:
            admitted = Event()
            outcome = []

            def run_admission():
                try:
                    outcome.append(admit())
                except Exception as exc:
                    outcome.append(exc)
                finally:
                    admitted.set()

            Thread(target=run_admission, name="xixi-dsh-admit-daily", daemon=True).start()
            while not admitted.wait(0.01):
                if cancel_event.is_set():
                    interrupt()
            result = outcome[0]
            if isinstance(result, Exception):
                if cancel_event.is_set():
                    interrupt()
                raise result
        else:
            result = admit()
        warned = False
        while True:
            if not warned and result.get("attachmentWarning"):
                self._warn_attachment(result["attachmentWarning"])
                warned = True
            status = result.get("status")
            if status == "completed" and isinstance(result.get("text"), str):
                return result["text"]
            if status == "stopped" and cancel_event is not None and cancel_event.is_set():
                self._check_cancel(cancel_event, before_submit=result.get("beforeSubmission", False))
            if status not in {"preparing", "accepted", "running", "completed"}:
                raise PlatformError("dsh_turn_failed", f"DSH 本轮未完成（{status}）", 502)
            if status == "running" and on_running and (cancel_event is None or not cancel_event.is_set()):
                on_running()
            remaining = deadline - time.monotonic() if deadline is not None else self.poll_interval
            if remaining <= 0:
                self._request(base + "/cancel", cancel)
                raise PlatformError("dsh_turn_timeout", "等待 DSH 回复超时，已请求中断本轮", 504)
            delay = min(remaining, self.poll_interval)
            if cancel_event is None:
                time.sleep(delay)
            elif cancel_event.wait(delay):
                interrupt()
            try:
                result = self._request(status_path)
            except PlatformError as exc:
                if timed or exc.code != "dsh_unreachable":
                    raise

    def authenticate_tool(self, authorization):
        if (self.mode != "dsh" or not isinstance(authorization, str)
                or not compare_digest(authorization.encode(), ("Bearer " + self._token).encode())):
            raise PlatformError("dsh_tool_unauthorized", "DSH 工具调用认证失败", 401)

    def handle_tool(self, request):
        if not isinstance(request, dict) or request.get("sessionKind") not in {"daily", "idle", "dream", "work", "think"}:
            raise PlatformError("dsh_tool_invalid", "DSH 工具请求格式无效")
        tool, args, request_id = (request.get(key) for key in ("tool", "args", "requestId"))
        if (not isinstance(tool, str) or tool not in OPERATIONS and not any(
                tool in tools for tools in (TASK_DAILY_TOOLS, TASK_WORK_TOOLS, TASK_THINK_TOOLS, DREAM_TOOLS, PRIVATE_TOOLS))
                or not isinstance(args, dict)
                or not isinstance(request_id, str) or not 1 <= len(request_id) <= 300):
            raise PlatformError("dsh_tool_invalid", "DSH 工具名称或参数无效")
        if tool in LIBRARY_WRITE_TOOLS and request["sessionKind"] not in {"daily", "think"}:
            raise PlatformError("dsh_tool_invalid", "整理会话只能查询图书馆")
        try:
            if tool in OPERATIONS:
                library = self.context.services.get("library")
                arguments = dict(args)
                if tool in {"library_read", "library_mark_delete", "library_cancel_delete"}:
                    arguments["id"] = arguments.pop("itemId")
                elif tool == "library_revise":
                    item_id = arguments.pop("itemId")
                    expected_version = arguments.pop("expectedVersion")
                    changes = arguments.pop("changes", None)
                    if changes is None:
                        changes = arguments
                    elif arguments:
                        raise ValueError("library_revise 不能同时提供 changes 和平铺字段")
                    if not isinstance(changes, dict) or not changes:
                        raise ValueError("修订至少需要提供一项修改字段")
                    arguments = {"id": item_id, "expectedVersion": expected_version, "changes": changes}
                elif tool == "library_record":
                    arguments.pop("requestId", None)
                if tool == "library_list":
                    dream = request["sessionKind"] == "dream"
                    if dream:
                        self.context.services.get("assistant").require_dream(request["sessionId"])
                    value = library.directory(arguments, dream=dream)
                else:
                    value = library.dispatch(OPERATIONS[tool], arguments, request_id)
            else:
                value = self._handle_task_tool(tool, args, request, request_id)
        except (PlatformError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        except (KeyError, TypeError):
            return {"ok": False, "error": "工具参数缺失或类型无效"}
        if tool in OUTBOUND_TOOLS and value["status"] != "sent":
            return {"ok": False, "state": value["status"], "error": value["error"], "data": value}
        return {"ok": True, "data": value}

    def _handle_task_tool(self, tool, args, request, request_id):
        kind = request["sessionKind"]
        scopes = {"daily": TASK_DAILY_TOOLS, "think": TASK_THINK_TOOLS,
                  "work": TASK_WORK_TOOLS, "dream": DREAM_TOOLS}.get(kind, ())
        if tool not in scopes:
            raise PlatformError("dsh_tool_invalid", "当前会话不能调用此工具", 403)
        if tool == "no_reply":
            if not self.require_owner_reply:
                raise ValueError("未启用主人来信回复检查")
            return self.context.services.get("assistant").mark_no_reply(request["sessionId"], request["inputId"])
        if tool == "send_message":
            return self.context.services.get("assistant").send_outbound(
                request["sessionId"], request["inputId"], request_id, request.get("origin"), args.get("text"), kind=kind)
        if tool == "send_image":
            if set(args) - {"path"}:
                raise ValueError("send_image 只接受 path 参数")
            return self.context.services.get("assistant").send_outbound_media(
                request["sessionId"], request["inputId"], request_id, request.get("origin"), "image",
                path=args.get("path"), kind=kind)
        if tool == "send_file":
            if set(args) - {"paths", "bundleName"}:
                raise ValueError("send_file 只接受 paths 和可选 bundleName 参数")
            return self.context.services.get("assistant").send_outbound_media(
                request["sessionId"], request["inputId"], request_id, request.get("origin"), "file",
                paths=args.get("paths"), bundle_name=args.get("bundleName"), kind=kind)
        assistant = self.context.services.get("assistant")
        if tool in AUTONOMY_TOOLS:
            autonomy = self._optional_service("autonomy")
            if autonomy is None:
                raise PlatformError("autonomy_unavailable", "自主活动插件未启用", 503)
            origin = assistant.active_origin(kind, request["sessionId"], request["inputId"])
            if tool == "wakeup_schedule":
                return autonomy.wakeup_schedule(args, creator=kind, session_id=request["sessionId"],
                                                origin=origin, request_id=request_id)
            return autonomy.wakeup_list(args) if tool == "wakeup_list" else autonomy.wakeup_cancel(args)
        if tool == EMERGENCY_TOOL:
            if set(args) != {"text"} or not all(isinstance(request.get(key), str) and SESSION_ID.fullmatch(request[key])
                                               for key in ("sessionId", "inputId")):
                raise ValueError("需要当前轮次和一段应急通知正文")
            return assistant.send_emergency_notification(request["sessionId"], request["inputId"],
                                                         request["sessionKind"], args["text"])
        if tool == "dream_read_dialogue":
            if set(args) - {"offset", "charOffset"}:
                raise ValueError("只支持在当前做梦范围内分页")
            return assistant.read_dream_dialogue(request["sessionId"], args.get("offset", 0), args.get("charOffset", 0))
        if tool == "task_create":
            origin = assistant.active_origin(kind, request["sessionId"], request["inputId"])
            return assistant.submit_background_task(args, request_id=request_id,
                origin={**origin, "sessionId": request["sessionId"], "kind": kind})
        if tool in {"ask_think", "message_daily"}:
            return assistant.message_session(kind, request["sessionId"], request["inputId"], request_id, args["text"])
        if kind == "think":
            assistant.active_origin(kind, request["sessionId"], request["inputId"])
        if tool == "session_list":
            return assistant.session_overview()
        if tool == "session_read":
            session = args["sessionId"]
            if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
                raise ValueError("DSH 会话编号无效")
            return self._request(f"/sessions/{session}/dialogue")
        if tool == "task_list":
            return {"items": assistant.list_tasks(args.get("limit", 20))}
        if tool == "task_cancel":
            return assistant.cancel_task(args["taskId"])
        if tool == "task_status":
            return assistant.task_status(args["taskId"])
        if tool == "task_result_read":
            if kind == "dream":
                if not isinstance(args.get("taskId"), str):
                    raise ValueError("需要本批任务编号")
                assistant.require_dream(request["sessionId"], args["taskId"])
            paging = {key: args[key] for key in ("offset", "limit") if key in args}
            if "artifactOffset" in args:
                paging["artifact_offset"] = args["artifactOffset"]
            if kind == "dream":
                paging.setdefault("artifact_offset", 0)
                result = assistant.read_task_result(args["taskId"], **paging)
                assistant.allow_dream_evidence(request["sessionId"], result)
                return result
            return assistant.read_task_result(args["taskId"], **paging)
        if tool == "task_artifact_write":
            return assistant.write_task_artifact(request["sessionId"], args, request_id)
        if kind == "dream":
            assistant.require_dream(request["sessionId"], evidence=args.get("artifactRef", ""))
        return assistant.read_task_artifact(args)


class Plugin:
    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - {"mode", "url", "tokenEnv", "timeoutSeconds", "agentPreset", "requireOwnerReply"}:
            raise ValueError("DSH 桥配置包含未知字段")
        if config.get("mode", "dsh") not in ("mock", "dsh"):
            raise ValueError("DSH 桥 mode 只支持 dsh 或 mock")
        if config.get("agentPreset", "standard") not in ("standard", "minimal"):
            raise ValueError("DSH 桥 agentPreset 只支持 standard 或 minimal")
        if not isinstance(config.get("requireOwnerReply", False), bool):
            raise ValueError("requireOwnerReply 必须是布尔值")
        timeout = config.get("timeoutSeconds", 300)
        if type(timeout) not in {int, float} or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("DSH 桥 timeoutSeconds 须为正数")
        if config.get("mode", "dsh") == "dsh":
            url = config.get("url", "http://127.0.0.1:18766")
            if not isinstance(url, str):
                raise ValueError("DSH 桥 url 须为文本")
            parsed = urlsplit(url)
            if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"} or not parsed.port
                    or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
                raise ValueError("DSH 桥 url 须为明确的本机 HTTP 地址和端口")
            token_env = config.get("tokenEnv", "XIXI_DSH_BRIDGE_TOKEN")
            if not isinstance(token_env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", token_env):
                raise ValueError("DSH 桥 tokenEnv 须为大写环境变量名")

    def start(self, context):
        settings = context.config
        self.validate_config(settings)
        mode = settings.get("mode", "dsh")
        token = ""
        if mode == "dsh":
            token = os.environ.get(settings.get("tokenEnv", "XIXI_DSH_BRIDGE_TOKEN"), "")
            if len(token) < 24 or not token.isascii() or not token.isprintable():
                raise ValueError("DSH 桥令牌环境变量须提供至少 24 个可打印 ASCII 字符")
            runtime = BridgeRuntime(settings.get("url", "http://127.0.0.1:18766"), token)
        else:
            runtime = MockRuntime(context.data_dir / "mock-dsh.sqlite3")
            context.add_cleanup(runtime.db.close)
        service = DshService(runtime, mode, token, context, settings.get("timeoutSeconds", 300),
                             settings.get("agentPreset", "standard"))
        health = service.startup_health()
        if mode == "dsh" and health.get("connectionMode") != "existing-dsh":
            raise ValueError("指定地址未提供现有 DSH 桥")
        self._status = {"mode": mode, "requireOwnerReply": service.require_owner_reply, "agentPreset": service.agent_preset, "dshVersion": health.get("dshVersion"),
                        "model": health.get("modelConnection", {}).get("validationModel")}
        if mode == "dsh":
            self._status["url"] = runtime.url
        context.services.provide("dsh_bridge", service)
        context.http.register("GET", "/status", lambda _request: dict(service.health(), lastAttachmentWarning=service.last_attachment_warning))
        context.http.register("GET", "/prompt-policy", service.policy.get)
        context.http.register("POST", "/prompt-policy", service.policy.save)

    def status(self):
        return dict(self._status)

    def stop(self):
        pass
