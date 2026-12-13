"""Owner-managed model sources and stable plugin bindings."""
import asyncio
import hashlib
import json
import time
import os
import tempfile
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit
from uuid import uuid4

from .errors import PlatformError
from .model_runtime import ModelBindings

KINDS = {"openai_responses", "openai_chat_completion", "openrouter_chat_completion"}


def identifier(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or value != value.strip() or not value.isprintable():
        raise PlatformError("invalid_model_id", "请填写有效的名称或模型 ID。")
    return value


def endpoint(value):
    try:
        parts = urlsplit(value)
        valid = (isinstance(value, str) and len(value) <= 2048 and parts.scheme in {"https", "http"}
                 and parts.hostname and not parts.username and not parts.password
                 and not parts.query and not parts.fragment and not any(c.isspace() for c in value))
        parts.port
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid:
        raise PlatformError("invalid_endpoint", "请输入完整的 HTTP(S) API 地址，不含账号、查询参数或片段。")
    return value.rstrip("/")


def checked_key(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or not all(33 <= ord(c) <= 126 for c in value):
        raise PlatformError("invalid_model_key", "请输入有效的 API Key。")
    return value


class ModelCatalog:
    def __init__(self, runtime):
        from ..modules.console.vault import CredentialVault

        self.path = runtime / "model-catalog.json"
        self.group_settings = runtime / "modules/group_chat/settings.json"
        self.vault = CredentialVault(runtime / "modules/console")
        self.lock = RLock()
        legacy = runtime / "modules/group_chat/providers.json"
        self.document = {"default": "", "sources": {}, "models": [], "revision": 0}
        source = self.path if self.path.exists() else legacy
        if source.exists():
            self.document.update(json.loads(source.read_text(encoding="utf-8-sig")))
            migrated = self._migrate_keys(self.document)
            if migrated or source == legacy:
                self._save(self.document)
            if legacy.exists():
                self._sanitize_legacy(legacy, source == legacy)

    def snapshot(self):
        # Published documents are replaced as a whole. A request keeps its original source and model.
        with self.lock:
            return self.document

    def _save(self, document):
        self._write(self.path, document)
        self.document = document

    @staticmethod
    def _write(path, document):
        fd, pending = tempfile.mkstemp(dir=path.parent, prefix=".model-catalog-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, path)
        finally:
            Path(pending).unlink(missing_ok=True)

    @staticmethod
    def _credential_name(source_id):
        if len(source_id) <= 80:
            return "model." + source_id
        return "model-sha256." + hashlib.sha256(source_id.encode("utf-8")).hexdigest()

    def _import_key(self, name, value, notes):
        previous = self.vault.read(name)
        if previous == value:
            return name
        if previous is not None:
            name += "." + uuid4().hex[:12]
        self.vault.put({"name": name, "value": checked_key(value), "notes": notes})
        return name

    def _migrate_keys(self, document):
        changed = False
        for source_id, row in document.get("sources", {}).items():
            if "key" not in row:
                continue
            keys = row.pop("key")
            keys = keys if isinstance(keys, list) else [keys]
            name = self._credential_name(source_id)
            notes = "模型渠道 " + source_id
            if keys and keys[0] and not row.get("credentialRef"):
                row["credentialRef"] = self._import_key(name, keys[0], notes)
            for index, key in enumerate(keys[1:], 2):
                if key:
                    self._import_key(f"{name}.legacy-{index}", key, notes + "的历史备用密钥")
            changed = True
        return changed

    def _sanitize_legacy(self, path, imported):
        legacy = json.loads(path.read_text(encoding="utf-8-sig"))
        changed = False
        for source_id, row in legacy.get("sources", {}).items():
            if "key" not in row:
                continue
            keys = row.pop("key")
            keys = keys if isinstance(keys, list) else [keys]
            active = self.document["sources"].get(source_id, {})
            name = self._credential_name(source_id)
            if keys and keys[0]:
                if (imported or keys[0] == self.resolve_key(active)) and active.get("credentialRef"):
                    row["credentialRef"] = active["credentialRef"]
                else:
                    row["credentialRef"] = self._import_key(name + ".legacy", keys[0], "旧群聊渠道 " + source_id)
            for index, key in enumerate(keys[1:], 2):
                if key:
                    self._import_key(f"{name}.legacy-{index}", key, "旧群聊渠道 " + source_id + "的备用密钥")
            changed = True
        if changed:
            self._write(path, legacy)

    def resolve_key(self, source):
        ref = source.get("credentialRef")
        value = self.vault.read(ref) if ref else None
        if value is None:
            return ""
        try:
            return checked_key(value)
        except PlatformError:
            return ""

    def _save_key(self, source_id, current, value, *, new_reference=False):
        value = checked_key(value)
        name = current.get("credentialRef")
        if not name or new_reference:
            return self._import_key(self._credential_name(source_id), value, "模型渠道 " + source_id)
        entry = next((item for item in self.vault.list_metadata() if item["name"] == name), {})
        self.vault.put({"name": name, "value": value, "notes": entry.get("notes", "模型渠道 " + source_id)})
        return name

    def delete_credential(self, name):
        with self.lock:
            if any(row.get("credentialRef") == name for row in self.document["sources"].values()):
                raise PlatformError("credential_in_use", "模型渠道正在使用此凭据。请先在凭据页更新密钥，或移除对应渠道。", 409)
            return self.vault.delete(name)

    def metadata(self):
        doc = self.snapshot()
        return {"sources": [{"id": name, "type": row["type"], "base": row.get("api_base") or "https://api.openai.com/v1",
                             "configured": bool(self.resolve_key(row)), "uses_proxy": bool(row.get("proxy")),
                             "credentialRef": row.get("credentialRef")}
                            for name, row in doc["sources"].items()],
                "models": [{**{k: m.get(k) for k in ("id", "model", "source", "modalities")},
                            "enabled": m.get("enabled", True)} for m in doc["models"]],
                "default": doc.get("default", ""), "revision": doc["revision"]}

    def key_status(self):
        data = self.metadata()
        return {"sources": [{"id": s["id"], "configured": s["configured"],
                             "models": [m["id"] for m in data["models"] if m["source"] == s["id"]]}
                            for s in data["sources"]]}

    def save(self, action, data):
        if not isinstance(data, dict):
            raise PlatformError("invalid_config", "请提交表单。")
        with self.lock:
            doc = self.document
            if action in {"source", "binding"} and type(data.get("create")) is not bool:
                raise PlatformError("invalid_config", "请指定新增或编辑。")
            if action != "key" and data.get("revision") != doc["revision"]:
                raise PlatformError("revision_conflict", "目录已更新，请刷新再保存。", 409)
            source_id = identifier(data.get("source"))
            sources = doc["sources"]
            source = sources.get(source_id)
            if action == "key":
                if source is None or set(data) != {"source", "key"}:
                    raise PlatformError("invalid_source", "请选择已有模型来源。")
                ref = self._save_key(source_id, source, data["key"])
                if ref == source.get("credentialRef"):
                    return self.key_status()
                update = {"sources": {**sources, source_id: {**source, "credentialRef": ref}}}
            elif action == "delete-source" and source is not None:
                if any(m["source"] == source_id for m in doc["models"]):
                    raise PlatformError("source_in_use", "请先移除或转移此渠道的模型绑定。", 409)
                update = {"sources": {k: v for k, v in sources.items() if k != source_id}}
            elif action in {"delete-binding", "toggle"} and source is not None:
                update = self._manage_binding(doc, source_id, data, action)
            elif action == "source":
                if data.get("create") == (source is not None):
                    raise PlatformError("source_conflict", "渠道名称已存在或原渠道已移除。", 409)
                kind = data.get("type")
                if not isinstance(kind, str) or kind not in KINDS:
                    raise PlatformError("invalid_model_type", "请选择接口类型。")
                base = endpoint(data.get("base"))
                row = dict(source or {})
                old_base = (row.get("api_base") or "https://api.openai.com/v1").rstrip("/")
                if data.get("proxy"):
                    row["proxy"] = endpoint(data["proxy"])
                elif data.get("clear_proxy") is True:
                    row.pop("proxy", None)
                if source and base != old_base:
                    if not data.get("key"):
                        raise PlatformError("new_key_required", "更改 API 地址时请重新填写密钥。")
                    row.pop("custom_headers", None)
                if data.get("key") or source is None:
                    row["credentialRef"] = self._save_key(source_id, row, data.get("key"), new_reference=base != old_base)
                row.update(type=kind, api_base=base)
                update = {"sources": {**sources, source_id: row}}
            elif action == "binding" and source is not None:
                name, model = identifier(data.get("id")), identifier(data.get("model"))
                current = next((m for m in doc["models"] if m["id"] == name), None)
                if data.get("create") == (current is not None):
                    raise PlatformError("binding_conflict", "绑定名称已存在或原绑定已移除。", 409)
                modes = list((current or {}).get("modalities") or ["text"])
                if "image" in modes:
                    modes.remove("image")
                if data.get("image") is True:
                    modes.append("image")
                row = {**(current or {}), "id": name, "model": model, "source": source_id, "modalities": modes}
                models = [row if m["id"] == name else m for m in doc["models"]]
                if current is None:
                    models.append(row)
                if data.get("default") and not row.get("enabled", True):
                    raise PlatformError("binding_disabled", "启用模型后才能设为默认。", 409)
                update = {"models": models, "default": name if data.get("default") or not doc["default"] else doc["default"]}
            else:
                raise PlatformError("invalid_source", "请选择已有渠道。")
            try:
                self._save({**doc, **update, "revision": doc["revision"] + 1})
            except OSError:
                raise PlatformError("config_write_failed", "保存失败，原配置仍有效。", 500) from None
            return self.key_status() if action == "key" else self.metadata()

    def _manage_binding(self, doc, source_id, data, action):
        name = identifier(data.get("id"))
        current = next((m for m in doc["models"] if m["id"] == name and m["source"] == source_id), None)
        if current is None:
            raise PlatformError("unknown_binding", "绑定已变更，请刷新。", 409)
        enable = data.get("enabled")
        if action == "toggle" and type(enable) is not bool:
            raise PlatformError("invalid_config", "请选择启用或停用。")
        if action == "delete-binding" or not enable:
            group = json.loads(self.group_settings.read_text(encoding="utf-8-sig")) if self.group_settings.exists() else {}
            fields = ("fallback_provider_id", "thinking_provider_id", "sticker_provider_id", "astra_provider_id")
            if any(group.get(field) == name for field in fields):
                raise PlatformError("binding_in_use", "此绑定已被群聊选用，请先在群聊设置中切换。", 409)
            if name == doc["default"] and any(m is not current and m.get("enabled", True)
                                              and self.resolve_key(doc["sources"][m["source"]]) for m in doc["models"]):
                raise PlatformError("binding_in_use", "请先将另一个可用绑定设为默认模型。", 409)
        if action == "delete-binding":
            return {"models": [m for m in doc["models"] if m is not current],
                    "default": "" if doc["default"] == name else doc["default"]}
        default = doc["default"]
        if not enable and default == name:
            default = ""
        elif enable and not default:
            default = name
        return {"default": default, "models": [{**m, "enabled": enable} if m is current else m for m in doc["models"]]}

    def test_binding(self, name):
        from .model_runtime import ModelUnavailable
        try:
            provider = ModelBindings(self).get(identifier(name))
        except ModelUnavailable:
            raise PlatformError("binding_unavailable", "此绑定未启用或未配置凭据。", 409) from None
        async def probe():
            return await asyncio.wait_for(provider.text_chat(prompt="Reply OK.", system_prompt="Reply briefly."), 30)
        started = time.monotonic()
        try:
            reply = asyncio.run(probe())
        except TimeoutError:
            raise PlatformError("model_timeout", "模型在 30 秒内没有响应。", 504) from None
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f"（HTTP {status}）" if type(status) is int else ""
            raise PlatformError("model_test_failed", "模型请求失败"+detail+"，请检查密钥、模型 ID 和网络。", 502) from None
        if not reply.completion_text:
            raise PlatformError("model_empty", "渠道响应成功，但没有返回文本。", 502)
        return {"latency_ms": round((time.monotonic() - started) * 1000)}

    def discover(self, source_id):
        import httpx
        source = self.snapshot()["sources"].get(identifier(source_id))
        if not source:
            raise PlatformError("invalid_source", "请选择已有渠道。")
        url = endpoint(source.get("api_base") or "https://api.openai.com/v1") + "/models"
        key = self.resolve_key(source)
        if not key:
            raise PlatformError("binding_unavailable", "渠道未配置凭据。", 409)
        headers = {"Authorization": "Bearer " + key, **(source.get("custom_headers") or {})}
        results, after = {}, None
        try:
            with httpx.Client(proxy=source.get("proxy") or None, trust_env=False, timeout=15,
                              follow_redirects=False) as client:
                for _ in range(100):
                    resp = client.get(url, headers=headers, params={"after": after} if after else {})
                    if not resp.is_success:
                        raise PlatformError("model_list_failed", f"渠道返回 HTTP {resp.status_code}。请检查地址和密钥，或手动填写模型 ID。", 502)
                    page = resp.json()
                    rows = page["data"]
                    if not isinstance(rows, list):
                        raise ValueError()
                    for row in rows:
                        model = identifier(row["id"])
                        arch = row.get("architecture") or {}
                        item = {"id": model, "image": "image" in (arch.get("input_modalities") or [])}
                        if isinstance(row.get("name"), str):
                            item["name"] = row["name"][:256]
                        if type(row.get("context_length")) is int and row["context_length"] > 0:
                            item["context_length"] = row["context_length"]
                        results[model] = item
                    if not page.get("has_more"):
                        return {"models": sorted(results.values(), key=lambda row: row["id"])}
                    cursor = page.get("last_id") or (rows[-1]["id"] if rows else None)
                    if not cursor or cursor == after:
                        break
                    after = cursor
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        raise PlatformError("model_list_failed", "未能读取完整模型列表，可重试或手动填写模型 ID。", 502)
