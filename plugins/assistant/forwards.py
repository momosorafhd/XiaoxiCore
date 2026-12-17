"""Render private QQ forwards without passing embedded media to DSH."""
from hashlib import sha256
import json
import os
import re
from tempfile import NamedTemporaryFile

LIMIT = 300


def render_node(node):
    if node.get("type") == "node":
        node = node["data"]
    parts = node.get("message", node.get("content"))
    if isinstance(parts, str):
        return re.sub(r"\[CQ:image(?:,[^\]]*)?\]", "【图片】", parts)
    if not isinstance(parts, list):
        raise ValueError("缺少转发消息段")
    chunks = []
    for part in parts:
        kind = part.get("type")
        if kind == "text":
            chunks.append(part["data"]["text"])
        else:
            chunks.append({"image": "【图片】", "forward": "【嵌套转发】",
                           "face": "【表情】", "file": "【文件】"}.get(kind, "【非文本】"))
    return "".join(chunks)


def prepare(message, bridge, directory, cancel):
    kept, cards = [], []
    for index, att in enumerate(message["attachments"]):
        if not isinstance(att, dict) or att.get("type") != "forward":
            kept.append(att)
            continue
        try:
            data = att["data"]
            nodes = data.get("content") or data.get("messages")
            if not nodes:
                nodes = bridge.forward_nodes(data["id"], cancel)
            if not isinstance(nodes, list) or not nodes:
                raise ValueError("空转发")
            lines = [render_node(node) for node in nodes]
        except Exception:
            cards.append("【合并转发读取失败，未取得正文】")
            continue
        size = sum(map(len, lines))
        header = f"【合并转发，共{len(lines)}条，{size}字】"
        if size < LIMIT:
            cards.append(header + "\n" + "\n".join(lines))
            continue
        preview = "\n".join(lines[:4])
        note = "【已按300字截断】" if len(preview) > LIMIT else ""
        excerpt = header + f"【预览前{min(4, len(lines))}条】\n" + preview[:LIMIT] + note
        identity = [message[k] for k in ("channel", "peer", "id")] + [index]
        key = sha256(json.dumps(identity).encode()).hexdigest()
        path = directory / (key + ".txt")
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf8", dir=directory, delete=False) as tmp:
                tmp.write("\n".join(lines))
            os.replace(tmp.name, path)
        except Exception:
            cards.append(excerpt + "\n【全文保存失败，只有预览】")
        else:
            cards.append(
                excerpt + "\n【系统提示】以上仅为转发消息预览。可以通过 `ask_think` 将全文路径交给思考会话，由思考会话派 `work` 阅读完整内容。"
                f"\n全文路径：{path}"
            )
    if not cards:
        return message
    return dict(message, attachments=kept, text="\n".join(filter(None, [message["text"], *cards])))
