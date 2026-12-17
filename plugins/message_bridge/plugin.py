import time
from pathlib import Path, PurePosixPath

from xixi_core.platform.errors import PlatformError
from xixi_core.qq_onebot_reverse import private_ipv4

from .history import collect, identifier, owner_message
from .media import (
    DEFAULT_ALLOWED_ROOTS,
    DEFAULT_BASE_DIR,
    DEFAULT_SHARE_CONTAINER,
    DEFAULT_SHARE_HOST,
    stage_files,
    stage_image,
    validate_file_paths,
    validate_image_path,
)
from .transport import ReverseTransport, disconnected


def _is_qq_id(value):
    return isinstance(value, str) and value.isascii() and value.isdigit() and not value.startswith("0")


class Plugin:
    @staticmethod
    def validate_config(config):
        mode = config.get("mode", "offline")
        if mode not in {"offline", "onebot_reverse"}:
            raise ValueError("mode 需要 offline 或 onebot_reverse")
        allowed = {"mode", "ownerId", "extraOwnerIds", "botId", "listenHost", "listenPort", "allowedPeerIp",
                   "reverseTokenFile", "historyIndex",
                   "mediaBaseDir", "mediaAllowedRoots", "mediaShareHostDir", "mediaShareContainerDir"}
        if set(config) - allowed:
            raise ValueError("消息桥配置含未知字段")
        for key, label in (("ownerId", "主人 QQ"), ("botId", "机器人 QQ")):
            value = config.get(key)
            if mode == "offline" and value in (None, ""):
                continue
            if not _is_qq_id(value):
                raise ValueError(f"{label}需要填写不带前导零的正整数账号")
        extra = config.get("extraOwnerIds")
        if extra is not None:
            if not isinstance(extra, list) or any(not _is_qq_id(x) for x in extra):
                raise ValueError("extraOwnerIds 需要由有效 QQ 号字符串组成的列表")
        all_owners = ([config["ownerId"]] if config.get("ownerId") else []) + list(extra or [])
        if config.get("botId") and config["botId"] in all_owners:
            raise ValueError("主人账号与机器人账号须分别配置")
        if mode == "onebot_reverse":
            for key in ("listenHost", "allowedPeerIp"):
                private_ipv4(config.get(key))
            if type(config.get("listenPort")) is not int or not 1024 <= config["listenPort"] <= 65535:
                raise ValueError("请指定非特权监听端口")
            if not isinstance(config.get("reverseTokenFile"), str) or not Path(config["reverseTokenFile"]).is_absolute():
                raise ValueError("reverseTokenFile 需要专用凭据文件的绝对路径")
            index = config.get("historyIndex")
            if index is not None and (not isinstance(index, str) or not Path(index).is_absolute()):
                raise ValueError("historyIndex 需要 SnowLuma 消息索引的绝对路径")
        container = config.get("mediaShareContainerDir", DEFAULT_SHARE_CONTAINER)
        if (not isinstance(container, str) or not PurePosixPath(container).is_absolute()
                or ".." in PurePosixPath(container).parts or "\\" in container):
            raise ValueError("容器共享目录需要 Linux 绝对路径")
        for key in ("mediaBaseDir", "mediaShareHostDir"):
            val = config.get(key)
            if val is not None and (not isinstance(val, str) or not val.strip() or not Path(val).is_absolute()):
                raise ValueError(f"{key} 需要绝对路径")
        roots = config.get("mediaAllowedRoots")
        if roots is not None:
            if not isinstance(roots, list) or not roots or any(
                    not isinstance(r, str) or not r.strip() or not Path(r).is_absolute() for r in roots):
                raise ValueError("mediaAllowedRoots 需要非空绝对路径列表")

    def start(self, context):
        self.validate_config(context.config)
        self.ctx = context
        self.config = context.config
        self.owner_ids = []
        if self.config.get("ownerId"):
            self.owner_ids.append(self.config["ownerId"])
        for oid in self.config.get("extraOwnerIds") or []:
            if oid not in self.owner_ids:
                self.owner_ids.append(oid)
        self.last_owner_id = self.owner_ids[0] if self.owner_ids else None
        self.transport = None
        self.last_input_error = None
        self.received = self.sent = 0
        if self.config.get("mode") == "onebot_reverse":
            token_path = Path(self.config["reverseTokenFile"])
            with token_path.open(encoding="ascii") as stream:
                token = stream.read(4097).strip()
            self.transport = ReverseTransport(dict(self.config, reverseToken=token),
                                              self._receive, context.logger)
            self.transport.on_link = self._link
            self.transport.start()
        context.services.provide("message_bridge", self)
        context.http.register("GET", "/status", lambda _: self.status())

    def _link(self, connected):
        try:
            self.ctx.services.get("assistant").channel_link(connected, time.time())
        except PlatformError as exc:
            if exc.code != "service_unavailable":
                self.ctx.logger.warning("私聊连接状态未同步（%s）", exc.code)
        except Exception as exc:
            self.ctx.logger.warning("私聊连接状态未同步（%s）", type(exc).__name__)

    def _receive(self, event):
        try:
            message = None
            matched_owner = None
            for oid in self.owner_ids:
                message = owner_message(event, self.config["botId"], oid)
                if message is not None:
                    matched_owner = oid
                    break
            if message is not None:
                self.last_owner_id = matched_owner
                result = self.ctx.services.get("assistant").receive(message)
                if result["accepted"]:
                    self.received += 1
                self.last_input_error = None
        except PlatformError as exc:
            if exc.code not in ("assistant_not_running", "service_unavailable"):
                self.last_input_error = exc.code
                self.ctx.logger.warning("私聊输入未接纳（%s）", exc.code)
        except Exception as exc:
            self.last_input_error = type(exc).__name__
            self.ctx.logger.error("私聊输入未接纳（%s）", self.last_input_error)

    def quoted_message(self, message, target, cancel):
        peer = self._resolve_peer(message)
        bot = self.config["botId"]
        raw = self.transport.call("get_msg", {"message_id": int(target)}, cancel_event=cancel, timeout=3)
        if (raw.get("message_type") != "private" or raw.get("group_id") not in (None, 0, "0", "")
                or str(raw.get("message_id")) != target or str(raw.get("self_id", bot)) != bot):
            return None
        sender = raw.get("sender") or {}
        author = str(sender.get("user_id") or raw.get("user_id"))
        recipient = str(raw.get("target_id") or "")
        if not ((author == peer and recipient in ("", "0", bot)) or (author == bot and recipient == peer)):
            return None
        name = str(sender.get("nickname") or sender.get("card") or "").strip()
        return name or ("助手" if author == bot else "主人"), raw.get("message")

    def forward_nodes(self, resource, cancel):
        if not self.transport or not resource:
            raise disconnected()
        result = self.transport.call("get_forward_msg", {"id": str(resource)}, cancel_event=cancel)
        return result.get("messages")

    def pull_unread(self, stopped_at, started_at, *, cancel_event=None, accounts=None, account_starts=None, default_start=None, retry_gap=False):
        if stopped_at is None:
            return []
        if not self.transport:
            raise disconnected()
        deadline = time.monotonic() + 5
        while not self.transport.connected.wait(.1):
            if cancel_event is not None and cancel_event.is_set():
                raise PlatformError("onebot_cancelled", "助手已中断启动补收", 409)
            if time.monotonic() >= deadline:
                raise disconnected()
        def call(action, params):
            return self.transport.call(action, params, cancel_event=cancel_event)
        if self.transport.stopping.is_set():
            raise disconnected()
        merged, failures, gaps = [], {}, {}
        for oid in accounts or dict.fromkeys([*self.owner_ids, *(account_starts or {})]):
            partial = []
            try:
                if oid not in self.owner_ids:
                    raise PlatformError("owner_removed", "账号已解除绑定", 409)
                start = default_start if default_start is not None else stopped_at
                start = min(start, (account_starts or {}).get(oid, start))
                merged.extend(collect(call, self.config["botId"], oid, start, started_at,
                                      self.config.get("historyIndex"), partial=partial, gaps=gaps, retry_gap=retry_gap))
            except PlatformError as exc:
                merged.extend(partial)
                failures[oid] = str(exc)
        # Stable ordering preserves each channel page's sequence even for equal timestamps.
        merged.sort(key=lambda item: item["time"])
        if failures or gaps:
            return {"messages": merged, "failures": failures, **({"gaps": list(gaps.values())} if gaps else {})}
        return merged

    def _media_settings(self):
        return {
            "base_dir": self.config.get("mediaBaseDir", DEFAULT_BASE_DIR),
            "allowed_roots": tuple(self.config.get("mediaAllowedRoots") or DEFAULT_ALLOWED_ROOTS),
            "share_host": self.config.get("mediaShareHostDir", DEFAULT_SHARE_HOST),
            "share_container": self.config.get("mediaShareContainerDir", DEFAULT_SHARE_CONTAINER),
        }

    def validate_image(self, path):
        cfg = self._media_settings()
        return validate_image_path(path, base_dir=cfg["base_dir"], allowed_roots=cfg["allowed_roots"])

    def validate_files(self, paths, *, bundle_name=None):
        cfg = self._media_settings()
        return validate_file_paths(
            paths, bundle_name=bundle_name, base_dir=cfg["base_dir"], allowed_roots=cfg["allowed_roots"],
        )

    def _resolve_peer(self, message):
        if not self.transport:
            raise disconnected()
        bot = self.config["botId"]
        peer = message.get("peer") if isinstance(message, dict) else None
        if not peer:
            peer = self.last_owner_id or (self.owner_ids[0] if self.owner_ids else None)
        channel = message.get("channel") if isinstance(message, dict) else None
        if peer not in self.owner_ids or (channel and channel != "onebot:" + bot):
            raise PlatformError("onebot_wrong_recipient", "回复消息所属会话与绑定不一致", 400)
        return peer

    def send(self, message, text):
        peer = self._resolve_peer(message)
        if not isinstance(text, str) or not text.strip():
            raise PlatformError("empty_reply", "渠道回复缺少正文")
        data = self.transport.call("send_private_msg", {"user_id": int(peer),
                                   "message": [{"type": "text", "data": {"text": text}}], "auto_escape": True})
        receipt = identifier(data.get("message_id") if isinstance(data, dict) else None)
        self.sent += 1
        return {"id": receipt}

    def send_image(self, message, path, *, validated=None):
        peer = self._resolve_peer(message)
        cfg = self._media_settings()
        info = validated if validated is not None else validate_image_path(
            path, base_dir=cfg["base_dir"], allowed_roots=cfg["allowed_roots"],
        )
        staged = stage_image(info, share_host=cfg["share_host"], share_container=cfg["share_container"])
        data = self.transport.call(
            "send_private_msg",
            {
                "user_id": int(peer),
                "message": [{"type": "image", "data": {"file": staged["containerFile"]}}],
                "auto_escape": True,
            },
            timeout=60,
        )
        receipt = identifier(data.get("message_id") if isinstance(data, dict) else None)
        self.sent += 1
        return {"id": receipt, "displayName": staged["displayName"], "bytes": staged["bytes"]}

    def send_file(self, message, paths, *, bundle_name=None, validated=None):
        peer = self._resolve_peer(message)
        cfg = self._media_settings()
        info = validated if validated is not None else validate_file_paths(
            paths, bundle_name=bundle_name, base_dir=cfg["base_dir"], allowed_roots=cfg["allowed_roots"],
        )
        staged = stage_files(info, share_host=cfg["share_host"], share_container=cfg["share_container"])
        data = self.transport.call(
            "upload_private_file",
            {
                "user_id": int(peer),
                "file": staged["containerPath"],
                "name": staged["displayName"],
            },
            timeout=90,
        )
        raw_file_id = data.get("file_id") if isinstance(data, dict) else None
        if not isinstance(raw_file_id, str) or not raw_file_id.strip():
            raise PlatformError("onebot_invalid_receipt", "渠道未返回有效文件编号", 502)
        file_id = raw_file_id.strip()
        self.sent += 1
        return {
            "id": file_id,
            "fileId": file_id,
            "displayName": staged["displayName"],
            "bytes": staged["bytes"],
            "bundled": staged["bundled"],
            "fileCount": staged["fileCount"],
        }

    def status(self):
        return {"mode": self.config.get("mode", "offline"), "connected": bool(self.transport and self.transport.connected.is_set()),
                "received": self.received, "sent": self.sent, "last_input_error": self.last_input_error,
                "connection_error": self.transport.last_error if self.transport else None,
                "ownerIds": list(self.owner_ids), "lastOwnerId": self.last_owner_id}

    def stop(self):
        if self.transport:
            self.transport.close()
