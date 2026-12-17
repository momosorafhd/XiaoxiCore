# XiaoxiCore · Agent 部署入口

目标是在一台 Linux 主机上部署一个独立的 QQ 私聊助手。先验证本机管理台，再接用户自己的 DSH（DeepSeek Harness，会话与工具执行宿主）和 OneBot（QQ 消息协议）。仓库提供 Core、桥接插件和通用提示模板。DSH、模型、QQ 客户端、账号和角色卡由部署者提供。

## 1. 确认实例边界

从仓库根目录执行命令。使用普通 Linux 用户、Python 3.12+、SQLite、时区数据和独立工作目录。确认 18910、18766、18912 三个回环端口可用。接入工具前与用户确认 DSH 可访问的目录和权限，后台工作能执行命令。

**本次升级需要一起更新 Core 和 DSH 桥接插件**。更新后重新加载两个服务。升级会为助手库和图书馆增加表、索引与字段，先在副本验证。新版本支持私聊引用、合并转发、跨日做梦、分段补收、记忆自动召回和首次闲时静默回看。详见[运行链路与验收](docs/开发与验收.md)。

**已有实例直接走升级流程**。停止收件，备份原版本、配置、数据目录、桥账本和 DSH profile（启动配置）。在副本上验证新版本，沿用原配置、凭据和数据路径。源码换位置时同步更新 plugins_dir 和 DSH 插件 URI。首次启动会逐项升级仍与 public-v1、v2 或 v2.1 出厂设置完全匹配且仍为版本 1 的旧注入，保留历史版本，不改角色卡和私人规则。回退时恢复成套备份。

**升级后检查 QQ 回复**。在「角色卡与注入」检查「主人消息正文」已启用且含 send_message，「输入来源与接收时间」默认关闭。编辑过的条目会保留，必要时先备份，再逐条点「载入默认正文」并保存。来信模板下轮生效，开场与系统提示需新建会话。核对 daily 的工具列表、实际调用及 QQ 回执，直接输出的文字不会发送。不要删除 persona.sqlite3。

## 2. 新建实例

~~~sh
umask 077
I="${XDG_CONFIG_HOME:-$HOME/.config}/xiaoxi-core"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-platform.lock
mkdir -p -m 700 "$I"
cp -n examples/user.json "$I/user.json"
~~~

让用户在本机填写 `$I/user.json`，并将自己的 UTF-8 纯文本角色卡保存为 `$I/role.md`。不要把账号、密码、令牌或角色正文粘贴到部署报告。三个字段都使用字符串。

| 字段 | 用途 |
| --- | --- |
| username | 主人的称呼，和角色卡一起写入 daily.role，与管理台登录无关 |
| qq | 接受私聊的主人 QQ |
| bot_qq | 登录 OneBot 的机器人 QQ，必须与主人不同 |

~~~sh
.venv/bin/python scripts/init_instance.py "$I"
.venv/bin/python -c 'import getpass; print(getpass.getpass("管理密码（至少 14 字符）"))' |
  .venv/bin/python run.py platform --config "$I/platform.json" --data "$I/data" --init-password-stdin
~~~

密码由用户在交互终端输入。初始化只执行一次，遇到已有实例会拒绝覆盖。两个输入文件只在初始化时读取。之后通过管理台修改角色与注入、消息桥账号。配置、数据库和 private 目录全部留在仓库外。

## 3. 启动并验证

~~~sh
I="${XDG_CONFIG_HOME:-$HOME/.config}/xiaoxi-core"
set -a
. "$I/private/core.env"
set +a
.venv/bin/python run.py platform --config "$I/platform.json" --data "$I/data"
~~~

在另一终端执行 `curl -fsS http://127.0.0.1:18910/health`。让用户登录 [本机管理台](http://127.0.0.1:18910)，检查模块无异常、角色卡已加载。此时 QQ 离线，助手停止收件。服务化时保留相同用户、环境文件、路径与工作目录。

## 4. 对接用户的运行环境

1. **DSH** 由部署 Agent 自行安装或适配已有宿主。参照[插件加载示例](docs/本机部署.md#接入自己的-dsh)，保留现有 profile 条目，将插件指向本仓库的 `packages/xixi-bridge/src/existing-dsh-plugin.mjs`，configFile 指向 `$I/private/bridge.json` 的绝对路径。初始化已生成凭据和两端配置，跳过手工生成步骤。核对桥监听 18766、回调 18910，启用 DSH 桥，在模型设置选择可用模型。若宿主接口不匹配，先适配并验证[桥接契约](docs/DSH.md)，保持助手停收。
2. **QQ** 让用户登录 SnowLuma 或兼容端。OneBot 反向 WebSocket 使用 Universal，连接 `ws://127.0.0.1:18912/xixi-onebot`，令牌取自 `$I/private/onebot.token`。管理台将主人私聊消息桥从离线改为接收反向连接，保存并重载。容器部署需单独配置监听地址、允许来源和挂载目录，见[接入说明](docs/本机部署.md#接入-qq-和主人白名单)。
3. **收件** 桥连接与账号核对成功后，启用助手，在「助手运行」启动收件。得到用户授权后验证一次私聊收发、非主人过滤和停机补收。确认每条消息只处理一次，发信有 QQ 回执。失败时先查事件与回执，避免重复发送。
4. **选配** 自主活动会主动运行模型、设置闹钟并可能联系主人，确认需求再启用。文件管理依赖独立 Unix 套接字服务和审计库，默认关闭。启用前按[文件服务隔离要求](docs/部署后检查清单.md#文件服务隔离)分离账号并配置套接字。向量检索需另备编码器与权重。局域网访问见 [LAN](docs/LAN.md)。

## 5. 回报验收结果

部署完成后逐项执行 [Agent 部署后检查清单](docs/部署后检查清单.md)，重点核对 Windows 平台差异和 DSH 版本兼容性。分别报告管理台、角色加载、DSH 桥、真实模型、QQ 收发、补收和选配模块的结果。未测项写明原因。不要用回环模拟结果代替实际送达。

消息进入 Core 后先入库，再由 daily（日常对话）决定是否调用 send_message。难题经 ask_think 交给 think（深思调度），由它派发 work（独立执行）。daily 和 think 共用角色，work 不加载角色卡。通用调度、交接、记忆整理、做梦和唤醒模板可在管理台编辑。

[测试范围](docs/验证范围.md) · [代码与验收](docs/开发与验收.md) · [MIT](LICENSE) · [第三方说明](THIRD_PARTY.md)
