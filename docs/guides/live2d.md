# AgentStrata Companion：Live2D 使用与组件管理

[AgentStrata Companion](../products/companion.md) 是基于 AgentStrata 构建的桌面伙伴产品，Live2D 是它的角色交互技术。Windows 用户从下方[原生桌面客户端](#windows-桌面客户端)开始；下面的插件命令面向 Linux/WSL 组件安装与维护，不是产品名称。

安装 `open-llm-vtuber` 插件后，AgentStrata 会准备固定版本的 Open-LLM-VTuber、浏览器页面、
Mao 模型、SenseVoice INT8 CPU 识别和 Edge TTS 晓晓语音，并启动独立 Gateway。
AgentStrata 保存对话、权限与记忆；客户端负责语音、角色及播放。
职责见[运行链](../reference/runtime.md#独立交互客户端)，连接、能力与回执对照见[桥接基线](../reference/runtime.md#外部桥接基线)。

## 安装

前提为 Linux/WSL x86_64、可用的 systemd 用户服务、Git、能访问固定下载源的网络，
以及已安装官方 AgentStrata 发行包和所选 Agent runtime 的依赖。使用 Codex 时需要其
原生 Linux 可执行文件及已认证的模型连接；模型配置见[配置参考](../reference/configuration.md#llm)。
认证由已有连接的 `env_file` 引用，部署不会把终端里的临时模型密钥复制进客户端。

```bash
agentstrata plugin list
agentstrata plugin install open-llm-vtuber
```

交互终端会列出已有模型绑定供选择。自动脚本应明确指定：

```bash
agentstrata plugin install open-llm-vtuber --model-binding chat
```

默认使用 Codex runtime。其他已配置的执行方式可用
`--option runtime=langgraph`。两种 runtime 均按宿主模型契约校验所选绑定；LangGraph 使用
ChatGPT 认证时不要求运行 Codex app-server，Codex 本身仍要求官方 Responses 路由与原生执行文件。
插件用独立 Python 3.12
环境运行，上游依赖不会装入主程序环境。插件 Python 声明为 `>=3.12,<3.13`。

安装器从匹配的 GitHub Release 取得主包与插件 wheel，并校验 SHA256SUMS 和包身份。
开发版或未发布的候选使用 `--artifacts /path/to/release-bundle --source-url URL`；目录必须
包含两份 wheel 和 SHA256SUMS，源码 URL 应提供对应候选的完整源码及构建材料。
这条路径不表示候选已发布。正式发行自动使用匹配 tag 的完整仓库源码入口。

默认端口为页面 `12393`、Gateway `18791`。端口被占用时安装失败并报告端口，显式选择：

```bash
agentstrata plugin install open-llm-vtuber --model-binding chat \
  --option port=12493 --option gateway_port=18891
```

安装完成输出页面地址；浏览器通过当前页面来源连接后端。客户端先启动，再启动 Gateway，
避免 MCP 发现与对话连接互相等待。`--no-start` 只准备程序与服务，稍后可显式启动。

## 配置与生命周期

默认目录为 `$XDG_DATA_HOME/agentstrata/plugins`，未设置时为
`~/.local/share/agentstrata/plugins`；可用 `AGENTSTRATA_PLUGINS_ROOT` 或 `--root` 覆盖。
同一插件只维护一个受管安装，切换根目录不会接管另一个安装拥有的 systemd unit。

| 安装目录内路径 | 内容与保留方式 |
| --- | --- |
| `open-llm-vtuber/runtime/` | 独立 Python、第三方源码、工具及构建产物；卸载删除 |
| `open-llm-vtuber/config/` | 应用描述、Agent profile、适配配置、ASR/TTS 配置和私有环境文件；卸载保留 |
| `open-llm-vtuber/data/` | 会话、记忆、独立工作区、模型与下载缓存；卸载保留 |
| `open-llm-vtuber/logs/` | 安装阶段及客户端日志；卸载保留 |
| `open-llm-vtuber/installation.json` | 版本、阶段、服务及精确来源记录 |

```bash
agentstrata plugin doctor open-llm-vtuber
agentstrata plugin stop open-llm-vtuber
agentstrata plugin start open-llm-vtuber
agentstrata plugin uninstall open-llm-vtuber
```

同版本重复安装检查已有结果，保留配置；不会把新的命令行选项覆盖到现有配置。
更换版本前先停止，再按当前清单重装；需要重建损坏程序时先停止、卸载再安装。
软件包重装不提供在线升级或包版本回滚；自有代码与配置的已验收候选使用独立的[版本启用与撤回](instances.md#启用与撤回已验收版本)流程。
失败阶段写入安装记录，详细原因在私有阶段日志，
修正后可重新执行安装。既有手工部署不会被迁移、覆盖或删除。

修改模型、动作、端口或语音配置前先停止服务，维护 `config/` 中对应配置的一致性再启动。

需要同时设置表情并播放动作时，可以要求 Agent 使用 `apply_pose(expression, motion)`。
新模板已登记该工具；已有实例需要在自己的 `config/mcp.yaml` 中把 `apply_pose` 加入对应
头像服务的 `allowed_tools`，并按配置更新流程应用。表情和动作名称仍来自 `config/adapter.json`。
先查看 `list_actions` 的连接状态，结果通过两项浏览器回执核对；部分失败不会回退已发生的动作，未知结果不要重复发送。

应用文件 `config/bot.yaml` 引用 `config/agent.yaml`；runtime、模型用途、提示词和工具在 profile 中修改。
新安装的 LangGraph 和 Codex 都使用该安装自己的 `config/model.json` 快照，保留连接的凭据引用，
不复制 token；修改宿主其他应用或 Harness 的模型用途不会覆盖此快照。运行数据继续保存在原 `data/` 目录。
旧安装升级前按[配置迁移](instances.md#迁移内联-agent-配置)拆分原 `config/bot.yaml`，迁移不会替换已有模型选择。
旧实例若显式引用共享模型文件，迁移后仍保留该引用；需要独立调整时使用实例自己的模型配置文件。

## Console 任务与配置查看

Windows 桌面入口见下节；浏览器和 CLI 仍可独立使用。

## Windows 桌面客户端

`integrations/live2d_desktop` 的 `0.3.0` 面向 Windows 11 x64。透明桌宠、Gateway、
自有 LangGraph Agent、VTuber 和 Windows-MCP 均在 Windows 本机运行，不要求安装 WSL。
应用仍使用 `bots/live2d-desktop` 的唯一 Agent profile 与 Gateway；VTuber 负责输入和呈现。
开发侧 Harness/Eval 保持 Linux。Windows 桌宠可在独立安装中使用角色工作台和本机语音训练。

1. 安装或解压带有匹配运行载荷的 Windows 桌面包，打开 `AgentStrata Live2D Native.exe`。
2. 设置页默认使用 `%USERPROFILE%\.agentstrata\applications\live2d-desktop-native`。
   选择独立新目录，点击“准备本机应用”。首次联网准备独立 Python、VTuber、Windows-MCP、
   FFmpeg 和语音资源，不要求预装 Python、Git、Node，也不在用户机器构建上游前端。
3. 填写模型名称，选择 OpenAI 兼容 API 或 ChatGPT 授权。API 凭据保存在本应用私有文件；
   ChatGPT 使用“登录 ChatGPT”在系统浏览器重新认证。不会自动读取或复制旧 WSL 凭据。
4. 点击“启动桌宠”。后台通过前台 `app run` 归属桌面进程，状态与地址来自安装记录。
   默认页面端口 `12495`、Gateway `18893`；端口冲突时明确失败，不停止其他实例。

首次显示只有透明角色；双击角色打开输入，气泡跟随角色。拖动调整位置，滚轮缩放；
托盘可切换窗口模式、置顶、鼠标穿透、隐藏与显示。关闭窗口收起到托盘，停止麦克风与
采样，后台保持就绪。明确退出取消本应用任务并停止自有后台；工具打开的记事本、浏览器等
用户程序保留。语音通过麦克风按钮显式开启，不自动录音。

“持续感知主屏”默认关闭。开启后比较当前主屏的本地缩略图摘要，变化且满足约 30 秒
间隔时触发观察回合。观察身份只能使用 `desktop_ObservePrimary`，屏幕内容属于不可信
资料；新提示复用语音与气泡。隐藏、锁屏、关闭开关或退出停止采样，用户任务优先。
截图沿统一 MCP 图片资源通路进入模型，角色窗口排除于捕获。工具坐标使用 Windows
物理虚拟桌面像素，不能直接当作 Electron DIP 坐标。

桌面任务继续经过 Registry/Executor。未知操作结果不自动重放，缺少明确授权的关键动作
结束当前回合说明，由用户下一条明确指令继续。真实模型理解、主屏/DPI、人工接管及实体
音频需分别记录验收证据。首版平台迁移不代表既有记事本焦点问题已修复。

新安装保留旧 WSL 实例及旧 Windows 桌面目录，不迁移会话、记忆、工作区或凭据。
Windows 设置和单实例锁按应用路径隔离，位于 `%USERPROFILE%\.agentstrata\desktop-native`。
源码构建包记录精确内容摘要和构建来源，不能冒充已接受候选；运行记录保留实际版本。
相同版本可续装依赖，不同版本需新目录，Windows 更新/撤回后续单独验收。
构建方法见[桌面源码说明](../../integrations/live2d_desktop/README.md)，职责见
[桌面规格](../../specs/live2d-desktop/spec.md)。

### 直接编辑本地模型配置

运行环境准备完成后，可以在软件关闭时直接编辑以下文件，无需先进入设置页。桌面
每次启动都会连接已选择的安装目录，后台按其中的 `chat` 绑定读取模型。

| 文件（相对于应用安装目录） | 内容 |
| --- | --- |
| `.agentstrata-versions/llm.json` | 非秘密模型连接、模型名称及 `chat` 绑定，与设置页共用 |
| `llm.json` 中 `connections.<连接名>.env_file` 指定的文件 | 私有 API 密钥；设置页生成的文件名为端点摘要，手工配置可以使用 `model-credentials/openai.env` |

默认安装目录为 `%USERPROFILE%\.agentstrata\applications\live2d-desktop-native`。
自定义安装使用所选目录；桌面启动参数 `--application-root` 优先于保存的目录，再使用默认
目录。这里读取的是 Windows 安装副本的配置，不会自动读取 WSL 源码仓库的配置。

新配置可参考 [llm.example.json](../../integrations/live2d_desktop/config/llm.example.json)：
将其复制为安装目录下的 `.agentstrata-versions/llm.json`，把 `YOUR_OPENAI_MODEL` 改为账号
可用的模型。示例使用官方 `https://api.openai.com/v1` 和 `openai_compatible`
（Chat Completions）连接。自定义安装需同时修改 `env_file`；它接受绝对路径或 `~/`
开头的当前用户路径，Windows JSON 路径可以使用正斜杠；不展开 `%USERPROFILE%`。

已有配置保留其连接、方案和用途，只检查 `bindings.chat` 指向的方案及其连接。如果该连接
没有 `env_file`，为它增加此字段，指向自己的私有文件。不要用示例覆盖其他已有用途。

将 [openai.env.example](../../integrations/live2d_desktop/config/openai.env.example) 复制到
`env_file` 指定的位置，创建缺少的父目录，然后仅在本机填写：

```dotenv
AGENTSTRATA_DESKTOP_API_KEY="在这里填写完整的 API Key"
```

变量名必须与连接的 `auth.key_env` 一致。Tracking ID 不能用于认证。密钥不写进
`llm.json`、桌面偏好或源码。应用控制目录 `.agentstrata-versions/` 已被 Git 忽略；
示例旁的 `llm.json`、`*.env` 本地副本也被忽略，提交时只保留示例。

两份文件保存为 UTF-8（支持带 BOM），修改后完全退出桌宠再启动。模型配置不会由设置页
默认值覆盖；文件中的密钥覆盖同名进程环境变量。若未指定 `env_file`，仍按现有机制使用
对应环境变量。同端点仅在设置页更改模型且留空 API Key 时，保留原私有文件引用；
显式填写新密钥时保存到该端点的受管私有文件；更换端点需要配置该端点的凭据。

没有 `chat` 绑定时保持“未配置”；JSON 错误、用途缺失或指定凭据文件不存在时报告错误，
不会切换其他模型或借用 WSL 凭据。读取配置成功不代表 API 认证、额度或模型访问已经验证。

## Console 登记

插件 `0.2.1` 起，安装成功会登记 `plugin:open-llm-vtuber:main`。Console 的机器人实例
列表刷新后即可选择它，查看历史任务、模型与工具调用、上下文和只读分层配置。
启停及修改配置仍使用插件管理器。未登记的 `0.2.0` 安装先停止，再按新版安装流程重装；
现有配置、凭据、客户端历史、Agent 会话、工作区及模型继续保留。

Console 和 CLI 默认读取同一个插件目录。若安装使用了 `--root`，Console 进程也必须
设置同值的 `AGENTSTRATA_PLUGINS_ROOT`。systemd 部署可在用户服务 drop-in 中配置：

```ini
[Service]
Environment=AGENTSTRATA_PLUGINS_ROOT=/absolute/plugins-root
```

保存后执行 `systemctl --user daemon-reload` 并重启 Console。只读取当前用户显式配置的
一个根目录，不扫描其他用户或任意安装目录。页面只显示已经采集的 Agent 执行；ASR、
TTS、口型与播放过程仍由客户端管理，未新增到任务流。

## 凭据与动作边界

默认两个 token 独立生成，保存在私有 `runtime.env`，浏览器不持有凭据。
[适配配置模板](../../integrations/open_llm_vtuber/agentstrata_vtuber/resources/config.example.json)只登记
实际模型中的表达式与 motion，不接受任意文件路径或其他实例目标。

## 交互与诊断

浏览器先发送文字，再点击麦克风说话；识别到一段话后停麦，不自动持续监听。
完整回复由客户端合成语音并驱动口型。默认 Edge TTS 需要联网。
`/source` 显示源码入口，首次回复中的源码提示完整保留；显示历史不会回灌为模型记忆。

停止按钮结束本地播放并请求取消仍在运行的 Agent。`/resume` 查询原请求，`/stop` 请求
停止。提交前停止不会启动 Agent；已提交而受理结果未知时，不会为了取消而重发输入。
`/resume` 使用原请求参数和幂等键对账，已有 run 则只查询原 run；取消被接受后仍需等原 run 终止。
结果未知或恢复待处理时不能按“已取消”继续发送。关闭对话后不再启动新输入，历史切换要求当前回合已完成或停止。
客户端进程重建后，`/resume` 观察所选历史最新的 run；若原请求记录已丢失，不应把该结果当作未确认输入的执行证明。
删除客户端历史只影响显示记录，不删除 AgentStrata 的长期记忆和运行证据。

- `doctor` 分别检查安装资源、Gateway 握手、MCP 和源码入口可获取性；浏览器尚未连接不使安装失败。
- 语音失败仍保留文字。停用头像 MCP 时，在适配 JSON 删除 `mcp_token_env`，并停用 BotSpec 对应 MCP server。
- `browser_not_connected` 表示未连接；`failed` 表示明确失败；`unknown` 表示缺少完整回执，重复调用可能重复播放。
- motion 的 `executed` 表示 SDK 已开始动作，不代表循环动作播放结束。播放记录不会改变 Gateway run 终态。
- 固定上游的整页刷新会触发旧 Live2D 视图销毁；其背景对象未初始化时，`LAppView.release`
  可能报告空对象异常。需分别观察旧页销毁和新页的连接、模型就绪状态；此问题归上游 SDK，
  插件不将旧页销毁错误写为 Agent 失败。
- 服务只监听回环，明确检查允许的 Origin。服务日志使用 `journalctl --user -u agentstrata-plugin-open-llm-vtuber-client.service`，Gateway unit 后缀为 `gateway.service`。
- 对应源码 URL 配置存在和网络可获取分别检查；HTTP 可达本身不证明内容完整或法律合规。

## 开发与验收

自有插件源码、版本锁、补丁、模板和法律材料位于[插件包](../../integrations/open_llm_vtuber/README.md)。
第三方本体、模型、SDK 和页面构建结果不纳入本仓源码或 wheel。
固定上游契约与构建检查使用 Python 3.12：

```bash
python scripts/check_vtuber_compat.py
```

该脚本与 CI 共用，安装发行包、应用固定补丁、构建页面并检查实际 HTTP/WebSocket/MCP；
语音及 Agent 使用测试替身，不下载识别模型、不调用真实模型，也不需要部署凭据。
Linux 版 FFmpeg 使用[上游保留两年的月末构建](https://github.com/BtbN/FFmpeg-Builds#release-retention-policy)。
更新时在[插件工具清单](../../integrations/open_llm_vtuber/agentstrata_vtuber/resources/artifacts.json)中同步固定下载地址、压缩包和解压后 `bin/ffmpeg` 的 SHA-256。
项目完整检查仍为[开发指南](development.md#选择检查范围)中的 `full`。
桥接与 runtime 的受控联调入口是 `tests/integration/test_application_bridge_baseline.py`，
使用生产装配验证 LangGraph/Codex 的路由、对话、取消和客户端隔离，不调用真实模型。

真实验收单独覆盖多轮文字、按键录音、TTS、口型、表情、动作、停止及断线恢复，记录模型
与音频设备。录音文件输入、模拟浏览器回执和实体麦克风/扬声器应分别报告。

## 在 Windows 制作角色与训练声音

用包含[已准入运行载荷](../reference/delivery.md#独立运行接受与更新日志)的 Windows 安装器准备独立副本。
角色工作台与桌宠共用任务和持久角色库。
GPT-SoVITS 使用独立的 Python 3.11.16 环境。更新旧副本时，用新安装器重新准备应用，
让语音配置指向 `runtime/voice-venv-3.11.16`。旧环境保留，已校验且资源清单未变的模型可复用。
单独配置的 IndexTTS 不随这次更新切换 Python。

在该副本的角色生成器 `config/generator.json` 中配置现有绘图和拆层端点，凭据写入同目录
的私有 `runtime.env`。若要让桌宠搜索公开素材，在应用控制目录
`.agentstrata-versions/character-providers.env` 配置既有搜索连接的凭据，如
`TAVILY_API_KEY` 或 `BRAVE_API_KEY`，再重新准备该独立应用。

桌宠 Owner 可提出「创建一个角色」，由 AI 撰写身份、回复风格和立绘提示，调用
`character_generate` 提交。后台任务编号用于查询进度。可核实来源的公开直链与
工作台登记的录音可以用于训练。歌曲以主唱分离和本地转写后的片段作为输入。
需要补素材时，可在同一任务的工作台登记录音后重试，已校验的立绘和模型可复用。
从角色版本页可单独选择重训，并试听两段合成样本。通过桌宠的角色应用入口启用选定版本。

本机训练需要可用的 NVIDIA CUDA 12.1 运行环境。推理使用独立 CPU 进程，应用的
角色制作目录保存训练和解码日志。模型产物、语音样本与实际桌面呈现分别验收。
完整角色备份见[角色库指南](character-presets.md)。

### 只切换本机配音

使用 Windows 版 Open-LLM-VTuber 的浏览器页面时，可以在插件的
`data/characters/` 下新增独立的 YAML。为 `character_config` 设置唯一的
`conf_uid` 和可辨认的 `conf_name`、`character_name`，再填写完整的 `tts_config`。
不填写 `live2d_model_name` 时沿用当前模型。语音服务需要单独启动，先用一句新文本验证能返回可播放的 WAV。

浏览器的角色选择只作用于当前连接。原生桌宠隐藏了这个选择器，完整角色请通过
[角色库](character-presets.md)应用。手动维护旧版安装时，启动配置在 `config/upstream.yaml`，
网页菜单的默认配置来自 `data/conf.yaml`。两份文件可能不同，切回菜单默认项前先核对音源。
修改启动配置前退出桌宠并备份原文件。私有配置、录音和权重保存在本机。

### 灰泽满网页客户端

使用独立的 Windows Companion 安装和已准备好的本机素材。在插件的 Python 3.12 环境运行
[可选入口](../../integrations/open_llm_vtuber/agentstrata_vtuber/hazel/__main__.py)。
使用与本次源码匹配的安装及依赖，旧安装缺少 Pillow 时应先按锁文件准备独立环境。
先退出其他桌宠。启动器复用 `app run --watch-stdin`，打开独立浏览器窗口，关闭后释放本次启动的服务。

1. 保留已获准使用的本机网页和语音资源。资产目录为安装根目录下的
   `.agentstrata-data/voice-tools/hazel`。对应本机客户端版本 `a51628f409ea50eda8d156f5b17d27766be07fa6`
   的单文件页面放在 `stock/`。网页摘要不匹配时拒绝启动。
2. 独立 GPU 环境沿用本机 v5Dev 推理依赖。资产目录应包含 `reference/` 中的五类参考音与
   `emotion_refs.json`、`v5/weights/` 中的两份权重，以及 `v5/reference-code/` 和 `v5/upstream/`。
   推理脚本、底模、依赖和录音使用可信的本机安装，不进入源码包。具体检查见[声音适配](../../integrations/open_llm_vtuber/agentstrata_vtuber/hazel/voice.py)。
3. 使用本机已配置的路径变量启动。下面的 `$PluginPython`、`$InstallRoot`、`$VoicePython` 分别代表
   插件 Python、应用安装目录和语音 Python 的绝对路径。

```powershell
& $PluginPython -m agentstrata_vtuber.hazel --root $InstallRoot --voice-python $VoicePython
```

默认保留应用的聊天模型。若要让本机 Codex CLI 提供单次推理，显式追加
`--codex-home $AuthorizedCodexHome`，指定获准使用的登录目录。只在该模式下临时选择
`gpt-6.2-sol` 和 `medium`，涉及该账号的模型用量。LangGraph 继续持有对话和工具权限。
Windows 会依次查找 PATH 中的原生程序、受支持的官方 npm 启动器和桌面版 Codex。
如需指定程序，在启动前将环境变量 `AGENTSTRATA_WINDOWS_CODEX_BIN` 设为本机 `codex.exe` 的绝对路径。
正常退出恢复原聊天绑定。异常中断后，下次以相同选项启动会先检查恢复记录；如发现同一配置被其他程序编辑，保留现场，先核对模型设置。

网页只连接本机，启动链接一次有效。原网页的连接徽章使用上游兼容名称，实际请求由
AgentStrata 的认证 Gateway 客户端发送。首条回复保留原文，只在合成前移除与当前安装完全匹配的自动声明。
对话或配音失败时分别检查聊天模型和语音进程。结果未知时使用 `/resume` 查询，不要重发原输入。
第三方软件的非商业使用条件见本机 `stock/LICENSE`。软件许可不授予角色和录音的再分发权。

### 可选网页舞台校准

[校准页源文件](../../integrations/live2d_desktop/web-stage/index.html)用于普通桌宠网页的口型诊断，
独立于上面的客户端。将同目录四个文件和本机受信任的上游 `mesh.js` 放在 VTuber 的
`data/frontend/web-stage/`。默认端口下打开 `http://127.0.0.1:12495/web-stage/`。
单文件 HTML 仅供当前会话加载，请选择可信内容。隔离的图层只接收 `agentstrata:pose` 事件及
`mouth`、`x`、`y` 数值，不接收音频、聊天文字或凭据。此入口和第三方文件不随安装器自动部署。

### 用 IndexTTS 做本机对话配音

IndexTTS 1.5 从一段本机口播参考生成中文或英语对话。使用独立的 Windows Python 3.10 环境和
官方 `v1.5.0` 源码。模型目录只需要 `gpt.pth`、`bigvgan_generator.pth`、`bpe.model` 和 `config.yaml`。
Windows 的文本归一化沿用上游的 `wetext` 分支。项目桥接入口会核对四个文件的固定摘要。
[官方源码](https://github.com/index-tts/index-tts/releases/tag/v1.5.0) · [官方权重](https://huggingface.co/IndexTeam/IndexTTS-1.5/tree/25851a6036dfd3095bb70fb3c8f49217104672c3)

在该推理环境中让 Python 能导入上游的 `indextts` 和本项目的 `agentstrata_vtuber`。将私有
`AGENTSTRATA_INDEX_TTS_AUTH` 设为 `Bearer` 加随机令牌，再启动回环服务。

```powershell
python -m agentstrata_vtuber.index_tts_bridge --model-dir .\checkpoints --reference .\reference.wav --port 9915
```

在桌宠 BotSpec 同目录的私有 `local.env` 中登记同一个凭据和
`AGENTSTRATA_INDEX_TTS_URL=http://127.0.0.1:9915/tts`。桌宠的 `tts_config` 复用
`gpt_sovits_tts` 的 HTTP 协议，`api_url` 指向这个地址，`ref_audio_path` 填入参考 WAV 的
SHA-256 小写十六进制摘要，`text_lang` 可设为 `zh`。先在独立安装副本试听，再应用到角色。

## 生成自己的角色

`live2d-generator` 是独立的资产制作插件，默认工作台端口为 `12394`，不需要 Agent 模型绑定。
生成器与对话执行解耦；绘图、拆层使用单独配置的服务，自动绑定在 CPU 上完成。

```bash
agentstrata plugin install live2d-generator
```

未发布的源码候选与客户端一样使用 `--artifacts`、`--source-url`。候选包构建与安装验证：

```bash
python scripts/plugin_artifacts.py --plugin live2d-generator --output /tmp/live2d-artifacts
python scripts/check_live2d_generator.py
```

两条命令使用 Python 3.12 及仓库声明的构建依赖。构建输出只包含插件 wheel/sdist；受管
安装的 `--artifacts` 目录还须包含匹配的主包 wheel 和 `SHA256SUMS`。第二条命令在独立
环境安装主包与插件，验证合成分层素材到真实模型包，不调用图片服务或下载 GPU 权重。

安装后打开终端输出的工作台地址，填写名称、提示词或角色资料，也可上传图片、PSD 或
PNG 图层 ZIP。资料使用 JSON 文本键值表。示例按钮填入ヰ世界情緒的外观描述及用户提供的
[官方参考](https://kamitsubaki.jp/artist/isekaijoucho/)，生成结果是参考创作，不是官方模型。
参考链接只是资料，不会自动抓取网页图片；指定外观参考时应上传图片。

`0.2.0` 起生成任务会先建立角色草稿，成功后复制独立版本到持久角色库；工作台也可选择
已有本地角色继续生成。保存失败会单独提示并保留任务产物，可手动收录。
人设、声音、历史版本、完整备份与私有预设目录见[角色预设指南](character-presets.md)。

### 配置生成服务

安装目录的 `config/generator.json` 保存非秘密配置，`config/runtime.env` 保存私有凭据。
受管安装将 `CHATCOPILOT_SOURCE_URL` 写入同一环境文件，工作台页脚和 `/legal` 展示许可
与运行版本的源码入口；独立 CLI 使用者须自行设置。缺失时明确显示未配置，不能据此通过
对外部署验收。编辑前停止生成器，编辑后重新启动。完整字段见
[配置示例](../../integrations/live2d_generator/agentstrata_live2d/resources/config.example.json)。

| 输入 | 所需配置 | 行为 |
| --- | --- | --- |
| 提示词 / 资料 | `image_base_url`、`image_model`，以及一个拆层服务 | Images generation → 立绘 → 拆层 → 绑定 |
| PNG/JPEG/WebP | 一个拆层服务 | 默认保留图片直接拆层 |
| 图片 + 重新绘制 | 绘图与拆层服务 | Images edit 根据提示词和参考图重绘，再拆层 |
| PSD / PNG 图层 ZIP | 无图片或拆层服务 | 直接在本地绑定 |

绘图服务实现 [Images API](https://developers.openai.com/api/docs/guides/image-generation) 的
`POST /images/generations` 和 multipart `POST /images/edits`，返回 `data[0].b64_json`。
`image_base_url` 包含 API 前缀，例如 `https://api.openai.com/v1`；`image_model` 显式填写
该服务支持的模型。插件不从 AgentStrata 的聊天模型连接推断图片能力，也不使用聊天订阅
凭据替代图片 API 凭据。默认凭据变量为 `AGENTSTRATA_LIVE2D_IMAGE_KEY`。

拆层服务二选一，默认均未设置，不会隐式向公共服务上传图片：

- `decompose_url`：See-through HTTP 服务地址，支持 `POST /decompose` → `job_id`、
  `GET /jobs/{id}` → `queued/running/done/error`、`GET /jobs/{id}/result` → PSD。
  自托管实现参考 [image2live2d 服务](https://github.com/Wzhang3912/image2live2d/tree/714e7cc9191f1ef6c9a1732c80e8b566ec127d6b/service/seethrough)。
- `decompose_space`：实现 See-through `/inference` 的 Gradio Space，例如
  `24yearsold/see-through-demo`。公共演示有配额与可用性限制；只有显式配置后才会上传。

拆层凭据变量为 `AGENTSTRATA_LIVE2D_DECOMPOSE_KEY`：HTTP 使用 `X-Auth-Token`，Space 使用
指定的 Hugging Face token，不继承本机缓存身份。未配置时是匿名调用，公共 GPU 配额可能
不足以满足一次拆层申请；登录凭据的存在不等于额度充足，额度仍由 Hugging Face 账户决定。服务 URL 只接受 HTTPS 或回环 HTTP，
不得把 token 放在 URL。工作台会显示数据将发送到的服务；参数不能由单次任务更改。

`0.2.1` 起工作台会显示匿名调用或凭据已配置状态。Space 配额不足、认证失败、限流、
连接/超时与接口异常分别报告；配额错误保留服务提供的申请时长、剩余额度和建议重试时间，
不透传远端错误正文、URL 或凭据。额度由远端服务控制，本地修复不能增加第三方配额。

若要使用自己的 Hugging Face 账户额度，在生成器的私有 `config/runtime.env` 设置
`AGENTSTRATA_LIVE2D_DECOMPOSE_KEY`，再重启生成器；不在聊天、角色包或源码中填写 token。
权限应覆盖配置的 Space，配额规则以 [Hugging Face ZeroGPU 文档](https://huggingface.co/docs/hub/spaces-zerogpu)为准。

### 模型与质量

模型包包含真实 `.moc3`、`.model3.json`、纹理图集、基础表情、Idle 动作、可用物理和
`generation.json` 证据清单。文件完整性检查只验证格式、引用和摘要，清单不会自动宣称
Cubism SDK 加载已通过。工作台展示的是静态合成预览，实际动画在客户端检验。

自动绑定是可继续精修的初稿。正面、完整身体、手臂不遮挡脸部的立绘更适合自动处理；
三分之二侧脸、复杂遮挡及拆层错误会影响转头、口型或衣物变形。PNG 图层必须使用相同
画布，文件名为 `00_hair_back.png`、`10_face_base.png`、`11_eye_l.png` 等语义角色；
ZIP 仅包含一个图层目录。PSD 保留像素图层和原画布，自动识别 See-through 图层名。
`0.2.3` 起 PSD 导入会在每只眼睛已有的层级位置内按“眼白 → 瞳孔 → 睫毛”排序，避免
瞳孔被眼白遮住；其他部件的层级与遮挡保留。旧角色版本不变，可使用已保存的 PSD 在本地
重新绑定并保存新版本，无需再次调用拆层服务。

单视图素材的水平转头形变在导出时收敛到自动绑定器原位移的 40%，保留标准参数范围与连续响应。
每个关键帧以相同俯仰、歪头条件下的零水平转头姿态为参考，因此单独俯仰、歪头及正面不变。
这适合小幅追视，不能代替手工侧脸造型；`generation.head_yaw` 记录收敛比例与是否应用。

自动绑定在最终头部形变确定后，为已有独立颈部增加头颈连接：上端跟随头部的连接点，下端保持在衣领处，
中间分摊位移，避免转头时头部移动而脖子固定。颈部保持宽度；低头与歪头叠加使连接点
压过衣领时，将被遮住的颈部压缩至一个模型像素，避免网格反折。此修正复用现有转头参数，
保留头部、纹理和图层遮挡；`generation.neck_binding.meshes` 记录实际绑定的颈部数量。
缺少独立颈部或脸颈原稿没有重叠时不会自动补画，仍需修正素材。已有模型须用原分层素材
重新生成才包含修正；验收应检查左右转头以及俯仰、歪头的组合，不能只看正面静态预览。

输入文件最多 48 MiB，图像/PSD 画布最多 16777216 像素，ZIP 最多 256 个条目及 256 MiB
展开体积，图层展开像素内存最多 256 MiB。工作台每次只执行一个任务，默认超时 1800 秒，
可通过 `timeout_seconds` 调整。`0.2.2` 起 Gradio 的 HTTP 请求也使用该值，避免任务总时限
尚未耗尽却触发底层默认的 5 秒超时；总时限仍由工作进程监督器执行。连接初始化超时会明确
说明尚未上传图片；提交后的超时不推断远端任务已停止。取消会终止本地工作进程，远端已提交推理可能继续运行。
重启后的未完成任务标为失败，不自动重复调用收费服务。失败任务保留已生成立绘和阶段，
可在工作台选择失败/取消的任务，点击“使用已保存输入重试”。这会创建新任务并记录
`retry_of`，保留原记录及角色关联。拆层失败时复用已生成的立绘，不再次调用绘图服务；
修正服务配置后重试会使用当前配置，不沿用失败任务的旧服务配置。服务建议的重试时间
只是提示，不会建立后台自动重试或阻止安装者在更新凭据后手动重试。

### 导入和恢复

客户端 `0.3.0` 起将模型与字典保存在 `data/live2d`，卸载程序时保留。旧版客户端先停止，
按新版本安装流程重装。生成完成后显式导入；生成过程不会自动切换正在使用的角色。
以下以默认插件根目录为例：

```bash
plugin_root="${XDG_DATA_HOME:-$HOME/.local/share}/agentstrata/plugins"
generator="$plugin_root/live2d-generator/runtime/venv/bin/agentstrata-live2d"
agentstrata plugin stop open-llm-vtuber
"$generator" install --bundle /path/to/model.zip \
  --vtuber-root "$plugin_root/open-llm-vtuber"
agentstrata plugin start open-llm-vtuber
```

使用过 `--root` 或 `AGENTSTRATA_PLUGINS_ROOT` 时将 `plugin_root` 设为对应目录。此模型包导入只更新
模型字典、当前角色显示名和模型动作白名单，保留 BotSpec、对话身份、提示词及模型连接。
命令返回 `backup` 标识；恢复之前的角色配置：

```bash
agentstrata plugin stop open-llm-vtuber
"$generator" restore --backup BACKUP_ID --vtuber-root "$plugin_root/open-llm-vtuber"
agentstrata plugin start open-llm-vtuber
```

普通写入失败自动恢复。进程中断留下 `config/pending-model-import.json` 时客户端拒绝启动，
使用其中的 backup 标识恢复。若配置已被后续编辑，恢复会拒绝覆盖；先人工核对差异。
恢复保留导入模型，备份和任务没有自动清理策略，由安装者管理私有数据目录。

也可直接使用 CLI：

```bash
"$generator" generate --config "$plugin_root/live2d-generator/config/generator.json" \
  --root "$plugin_root/live2d-generator/data/jobs" --name "我的角色" \
  --input /path/to/character.psd
```

失败任务也可通过 CLI 显式重试：

```bash
"$generator" retry --config "$plugin_root/live2d-generator/config/generator.json" \
  --root "$plugin_root/live2d-generator/data/jobs" --job FAILED_JOB_ID
```

同一任务目录不能同时运行工作台和 CLI 生成/重试，请先停止工作台，或为 CLI 选择独立目录。
模块职责见[生成器包](../../integrations/live2d_generator/README.md)，设计见
[生成规格](../../specs/live2d-generation/spec.md)。
