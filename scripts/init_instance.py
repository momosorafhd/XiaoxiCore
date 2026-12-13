"""Initialize one private instance from user.json and role.md. Never update live data."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages/xixi-core"))
from xixi_core.modules.persona import PersonaStore
from xixi_core.platform.config import validate_document


def initialize(folder):
    os.umask(0o077)
    folder = folder.expanduser().resolve()
    if folder.is_relative_to(ROOT):
        raise ValueError("实例目录请放在仓库外")
    profile = json.loads((folder / "user.json").read_text(encoding="utf-8-sig"))
    if not isinstance(profile, dict) or set(profile) != {"username", "qq", "bot_qq"}:
        raise ValueError("请按示例填写 username、qq、bot_qq")
    name, owner, bot = (profile[key] for key in ("username", "qq", "bot_qq"))
    if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
        raise ValueError("username 需要 1 到 80 个可打印字符")
    if owner == bot or not all(isinstance(q, str) and q.isascii() and q.isdigit()
                               and not q.startswith("0") for q in (owner, bot)):
        raise ValueError("主人和机器人 QQ 应是两个不同的正整数字符串")
    card = (folder / "role.md").read_text(encoding="utf-8-sig").strip()
    body = f"主人的称呼是{name.strip()}。\n\n{card}"
    if not card or len(body) > 100000:
        raise ValueError("角色卡不能为空，含称呼最多 100000 字符")
    if any((folder / key).exists() for key in ("private", "data", "platform.json")):
        raise FileExistsError("已存在实例文件，请沿用原实例，初始化不会覆盖")
    private = folder / "private"
    workspace = private / "workspace"
    config = json.loads((ROOT / "platform.example.json").read_text(encoding="utf8"))
    config["plugins_dir"] = str(ROOT / "plugins")
    modules = config["modules"]
    modules["message_bridge"]["config"].update(
        ownerId=owner, botId=bot, listenHost="127.0.0.1", allowedPeerIp="127.0.0.1",
        listenPort=18912, reverseTokenFile=str(private / "onebot.token"),
        mediaBaseDir=str(workspace), mediaAllowedRoots=[str(workspace / x) for x in ("scratch", "projects")],
        mediaShareHostDir=str(private / "qq-share"))
    modules["dsh_bridge"]["config"] = dict(mode="dsh", url="http://127.0.0.1:18766",
                                          tokenEnv="XIXI_DSH_BRIDGE_TOKEN")
    validate_document(config)
    subprocess.run([sys.executable, str(ROOT / "scripts/init_bridge_secrets.py"), str(private)], check=True)
    for directory in (workspace / "projects", workspace / "scratch", private / "qq-share"):
        directory.mkdir()
    db = folder / "data/modules/persona/persona.sqlite3"
    db.parent.mkdir(parents=True)
    persona = PersonaStore(db)
    try:
        item = persona.injections.get("daily.role")
        persona._set_injection(dict(id="daily.role", expectedVersion=item["version"], body=body))
    finally:
        persona.close()
    with (folder / "platform.json").open("x", encoding="utf8") as output:
        json.dump(config, output, ensure_ascii=False, indent=2)
    print("实例已生成。请初始化管理密码，再接入外部 DSH 和 OneBot。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    initialize(parser.parse_args().folder)
