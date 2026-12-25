# 消息运行链

修改 Channel、Gateway、Application 或 ACP 接入时阅读。身份与文件规则见 [身份与资源](identity-resources.md)。

本页说明 AgentStrata 四层 Agent 运行系统的消息链。Agent 层内的 AgentRuntime 负责统一执行入口与能力装配，
自有 LangGraph 循环及可选 Codex 执行的边界见 [Agent](agent.md)；Harness 与 Eval 在消息链之外开发和验证下一版本。

## 主要交接

准入后，Gateway 确定性响应 `/source`，所有已获准的用户均可查看许可、署名与对应源码；
此命令不进入 Agent、工具或自动记忆处理。普通回复在当前会话对每个用户首次成功投递时
附一行源码提示，群内用户分别记录；提示只进入投递文本，不改写模型结果与会话历史。
客户端通过事件订阅或 `runs.get` / `runs.latest` 轮询读取相同展示正文；运行记录的
`display_suffix` 单独保存提示，`final_text` 保留原文。达到执行上限并正常完成的可见回复也
计作已提示；没有可见回复的失败或取消不计。
会话或进程重建后可再次提示。配置与对应源码要求见[公开契约](publication.md#许可与对应源码)。

Channel 转换平台帧并负责实际传输；Gateway 采信身份、调用准入策略并协调 session/run 与交付；Application 准备 actor、工作区、上下文并提交交换；Agent 执行模型和工具。

实例宿主通过渠道装配函数绑定 driver、资源获取器、准入输入与出站策略，Channel 不读取
BotSpec 或授予权限。QQ 文件投递沿用组合请求，微信逐段投递；Application 只消费
`DeliveryBatchResult` 中的预期请求数与实际回执，不再按返回对象类型推断渠道行为。
每次请求独立落库，部分确认、失败或未知结果不构成完整交付，也不自动重发。

交接采用现有事件、PreparedTurn/TurnOutcome 与 AgentTask/AgentEvent/AgentResult。准入可提前终止，ACP 可直连 Gateway，隔离测评可调用 Agent。资源下载经受控端口请求，不改变依赖和授权顺序。

## 源码入口

- [src/chatcopilot/channels](../../src/chatcopilot/channels)
- [src/chatcopilot/gateway](../../src/chatcopilot/gateway)
- [src/chatcopilot/application](../../src/chatcopilot/application)
- [src/chatcopilot/contracts/turns.py](../../src/chatcopilot/contracts/turns.py)
- [tests/unit/test_gateway_application_dispatcher.py](../../tests/unit/test_gateway_application_dispatcher.py)

## Gateway/Application 交接

Application 的 `ActorTurnExecutor` 准备回合、管理 actor 和待确认交换，`execute()` 只返回 `TurnOutcome(result, exchange)`，不暴露 actor_state。`ExchangeRef` 是绑定本进程、本轮、session 和 Principal 的不透明引用；Gateway 保留准入、run、取消、outbox、交付和 writer generation。Provider 确认且 generation 仍有效后调用 `commit_exchange()`，Application 复检 envelope/receipt 绑定并幂等提交；未确认群交换由 `discard_exchange()` 丢弃并逐出 actor。交付已确认而 journal 失败不能改写为未送达或自动重发。

生产 Channel 的 `accept_inbound()` 在身份与准入通过、ingress 持久化后返回；Gateway 从既有
ingress 表调度长回合，不让 OneBot 接收 worker 等待整个 Agent。默认最多 8 个并发回合及
1,024 条待执行/执行中消息，均由 [gateway 配置](configuration.md#gateway) 调整；容量耗尽
明确拒绝新消息，不逐出已接受消息。每个精确 conversation key 按持久化插入顺序执行，
不同会话不再因哈希锁碰撞串行。空闲与取消等待者退出后释放 Channel 会话锁。

QQ 传输 worker 每次交接完成后让出事件循环，避免积压消息的同步持久化连续占用调度，
延迟已经接受的回合和出站确认；这不改变准入及持久化顺序。

同步 `handle_inbound()` 等待本条执行结果；取消会终止该条执行。停止 runtime 时取消活动
回合，尚未开始的 accepted ingress 保留，重启用保存的 Principal 恢复；已开始且无法确定
结果的记录继续遵守既有恢复规则，不自动重放。OneBot 接收队列默认 256 条，短时排队采用
有界背压，不因队列暂满主动断开连接；接收预算不保证 provider 在外部断连时补发消息。

OneBot 入站帧默认 4 MiB，可配置到 16 MiB；单文本段最多 256 Ki 个字符、每条最多
512 段。规范化 ingress JSON 单独允许 8 MiB，普通控制状态 JSON 仍限 1 MiB；配置更大
原始帧并不会绕过规范化落库预算。准入、账号、证据与资源绑定校验仍在持久化前执行。

## RuntimeAdapter 创建具体 session

生产 QQ 会话通过 ActorSessionFactory 注入绑定工作区与 Gateway session 的 FileSender。
文件在工作区内读取并校验，投递经真实 ChannelRuntime 与 OneBot driver；只有当前 run 仍活动且
完整 provider acknowledgement 匹配时返回成功。图片工具与最终文本拥有各自的出站和回执，不将文本
回复回执当成图片交付证据。发送结果未知时不自动重试。

QQ 出站资源的单段与每条消息合计预算均为 64 MiB 编码字符（包含 base64 内容和
`base64://` 前缀，文件发送工具单文件上限为 48 MiB 减 9 字节）；OneBot 出站帧默认及配置上限为
128 MiB，Gateway 出站 envelope 与完整任务结果 JSON 的落库上限均为 128 MiB，
成功和失败终态使用同一结果预算；普通控制状态 JSON 仍限 1 MiB。
文件发送器在提交前检查资源合计预算，实际交付仍取决于 provider 回执。

URL 图片下载与快捷发送复用该单文件及合计资源预算；显式 `max_bytes` 超限直接报错，
不再静默压低。快捷发送取消固定 5 张限制，在协议消息结构与合计资源预算内一次交付；
不自动拆分或重试。下载工具的 `limit` 默认仍为 3，允许显式增加。部分下载失败或预算
耗尽时只交付已成功下载的图片，并报告失败；没有下载成功时不发送。

QQ 入站附件预算为每条消息 32 个、单个 64 MiB、合计 256 MiB；Agent 图片文件校验
采用相同单文件上限，仍验证 MIME、内容签名、大小及哈希。下载 socket 等待为 60 秒，
每批下载预算为 300 秒：入站等待到期取消获取且不发布文件，URL 下载在候选、重定向、
读取及发布前检查同一截止时间。系统 DNS 和已开始的阻塞操作不能被同步截止检查强制终止。

OneBot 回执等待由 [channels.qq.action_timeout_seconds](configuration.md#channelsqq) 配置，
文件发送器的跨线程等待在其基础上增加 15 秒。结果未知不转化为可安全重试。

通用 AgentRuntime 只准备公共输入，LangGraph/Codex adapter 创建各自 session；`RuntimeOpenRequest.options` 只承载类型化目录、隔离、恢复和角色提示参数，不传构造函数。

Gateway 群共享历史保存完整的用户与助手正文，不再在写入时截成 12,000/24,000 字符。现有 JSONL 格式保留，按最多 500 轮及 256 MiB 总容量轮转；旧记录中已经截断的内容无法恢复。模型上下文投影最多取 48 轮、64,000 个正文字符，超出部分明确标记截断，投影不改写存储正文。

## 新增 Gateway 通道

新的原生传输放在 `channels/<name>/`，实现连接生命周期、codec、provider capability、资源获取与回执，并在实例装配入口显式接线；不能分配 AgentStrata 角色或授权工具。`platforms/<name>/adapter.py` 的 `ADAPTER` 自动发现只保留给尚未迁移的 legacy edge；平台分支仅限装配入口，不进入共享执行逻辑。

## 独立交互客户端

本地客户端通过既有认证 WebSocket Gateway 提交对话；`gateway.clients` 声明宿主采信的
客户端 ID、凭据环境变量与角色。没有原生渠道时，实例就绪只要求实际装配的 Gateway
组件；原生渠道实例仍要求渠道已就绪。会话、取消、查询与恢复沿用现有 RPC，客户端不能
借此伪装为 QQ/微信 actor。客户端实例使用独立数据目录。

可选角色适配位于 `integrations/open_llm_vtuber`。对话复用 GatewayClient；语音和头像
留在客户端，动作经现有 MCP 和工具权限机制执行。播放反馈只记录客户端呈现事实，不改变
AgentResult、Gateway 最终回复或原生 Channel 的交付契约。操作见[Live2D 接入](../guides/live2d.md)。

`integrations/live2d_generator` 是独立资产制作插件，通过图片/拆层服务和自动绑定器输出
标准模型包，不参与 AgentRuntime 或 Gateway 回合。生成结果由维护者显式导入停止的
VTuber 客户端，模型和动作白名单保存在客户端持久数据目录；导入不修改 Agent 身份或
模型连接。职责与交付边界见[生成规格](../../specs/live2d-generation/spec.md)。

独立桌宠应用 `bots/live2d-desktop` 用应用专属服务和私有组件目录绑定 VTuber，呈现组件
不再创建第二份 Agent profile 或 Gateway。桌面只调用通用应用 CLI；主屏采样、变化检测
和通知呈现属于接入组件，模型选择与任务循环继续使用自有 Agent。后台观察用单独受限
客户端，Windows 句柄、主屏物理坐标和采样由 Windows-MCP 适配器处理。

## 外部桥接基线

Live2D 和 QQ/NapCat 使用现有接口连接 Agent，不增加统一 Bridge 驱动或第二套会话管理。
独立客户端导入 `GatewayWebSocketClient` 时只加载协议与校验逻辑。Gateway 包按需加载服务端组件，客户端无需为连接 Gateway 安装宿主的图像处理依赖。
应用文件引用 Agent profile，`agents.runtime` 选择 LangGraph/Codex；连接、模型和认证由宿主既有契约校验。
宿主显式收到的实例环境同时用于 Gateway 与模型装配，不能退回读取另一个进程模型配置。

| 边界 | Live2D / Open-LLM-VTuber | QQ / NapCat |
| --- | --- | --- |
| 连接 | 后端 GatewayWebSocketClient，浏览器使用客户端自己的 WebSocket | OneBot v11 正向 WebSocket Channel |
| 配置 | `config/adapter.json` 的 Gateway 地址、client_id、凭据引用；`config/agent.yaml` 选择 runtime | `channels.qq` 的 endpoint/account/token 引用；独立 Agent profile 选择 runtime |
| 能力 | 文字、按键语音及完整回复；可选 MCP 的 list_actions、set_expression、play_motion、apply_pose | 文本、结构化 @、引用与已支持的图片/文件资源；动作由 OneBot codec 显式构造 |
| 身份权限 | Gateway 绑定客户端角色与会话归属；头像端点要求独立凭据、回环和允许的 Origin | 验证连接凭据、登录账号、消息来源与准入；文本和 provider 昵称不能提升角色 |
| 工具 | 角色动作经过既有 ToolRegistry/MCP 权限与本地模型、动作白名单 | 宿主工具仍经同一 Registry/Executor，Channel 不授予工具权限 |
| 就绪 | Gateway 就绪、浏览器已连接、语音可用是不同事实 | get_login_info 与配置账号一致后渠道才就绪；实际消息交付另看回执 |
| 取消 | 提交前停止不发 chat.send；已受理后针对原 run 请求取消 | 宿主取消 Agent 执行；已发出的 provider 动作不能由取消自动撤回 |
| 结果 | Agent run 终态、头像动作回执、客户端播放事实分别记录 | Agent 结果与 provider_acknowledged 分别记录；回执不证明收件人已读 |

LangGraph 可使用模型契约支持的 API Key 或 ChatGPT 认证；选择认证方式不会自动改写 runtime。
Codex 仍要求受支持的官方 Responses 路由与原生 app-server。Live2D 新安装保存实例模型配置快照，
凭据保持引用；两类接入的工作区、会话与记忆由各自实例持有。

Live2D 对尚未获知 run_id 的输入保留原参数和幂等键；普通重连只能用同一请求对账，
收到停止后禁止自动重发该输入。用户显式 `/resume` 才重新对账或观察原 run。
取消回执必须匹配 session/run；接受取消不等于任务已终止，终态由原 run 的查询确认。
恢复待处理、错误回执和缺少确认均保持未知，迟到回执不能清除另一请求；关闭后不接受新输入。
客户端进程重建后，若本地原参数和幂等键已丢失，`/resume` 只能观察该历史的最新 run，
不能据此认定中断前未确认的输入已经执行；M2 不新增客户端持久化任务库。

QQ 的发送、等待回执和取消各自保留边界。发送过程中取消会释放本地待回执资源，
但不说明 provider 没有执行；Gateway 沿既有 outbox 记录确认或未知，不自动重发未知交付。
两类桥接均不承诺副作用恰好发生一次。

Live2D 的 `apply_pose(expression, motion)` 复用原动作控制器，在一次 MCP 写调用中先设置表情，
只有表情的浏览器回执为 `executed` 才派发动作。返回分别保留 `expression`、`motion` 回执和
`motion_dispatched`；该标记只表示是否调用动作控制器，浏览器是否实际收到或执行仍以回执为准。
首项失败或未知时第二项不派发。第二项失败不会撤销已执行的表情，
整体状态沿用最后实际执行步骤的状态，未知结果不自动重试。宿主工具权限、Origin、凭据和动作白名单保持原边界。

生产装配基线见[桥接与 runtime 联调](../../tests/integration/test_application_bridge_baseline.py)。
它覆盖两类接入与两个 runtime，使用真实 Application/Gateway/Channel/RuntimeAdapter，
模型响应、Codex app-server 事件及 OneBot 对端使用受控替身；Live2D 头像凭据、Origin、动作名称与回执由
[适配契约测试](../../tests/unit/test_vtuber_integration.py)及安装后的 HTTP/WebSocket/MCP 检查覆盖。
这些是受控运行证据，真实模型、QQ 交付、浏览器动作体验和语音设备分别验收；
M3 的 [Agent 与桥接 Suite](evaluation.md#agent-与外部桥接评测)将这些链路接入现有 Eval，
提供独立事实评分、源码绑定和候选对照；真实模型与外部交付的改进证据仍按[主计划](../../specs/application-harness-framework/spec.md) M7 验收。

## 外部软件插件管理

`agentstrata plugin list/install/doctor/start/stop/uninstall` 是维护者显式调用的运维入口。
静态清单选择独立发行包；管理器创建环境、保存一个当前安装记录，通过插件命令准备程序
并管理其返回的 systemd 服务。插件实现不导入 Agent 核心进程。软件下载、版本组合、
补丁、构建及配置归插件；通用 CLI 将 `--option KEY=VALUE` 原样交给插件解释。

实现分为[清单](../../src/chatcopilot/plugins/catalog.py)、
[安装记录](../../src/chatcopilot/plugins/repository.py)、
[管理用例](../../src/chatcopilot/plugins/service.py)和
[进程与服务适配](../../src/chatcopilot/plugins/runtime.py)。
基础安装维护当前安装和归属明确的服务，不自动寻找端口。M5 另行保存已验收源码版本，
通过受管启动器切换和撤回，机制见[实例版本](delivery.md#已验收版本启用与撤回)。
服务显式声明 `versioned` 才接入该启动协议；其他服务继续沿原命令运行。
插件包修复随现有发行链交付，第三方本体与用户状态留在安装目录。

VTuber 的独立 Owner BotSpec 是该插件模板，不是所有插件的强制形态。
应用描述引用独立 Agent profile，LangGraph/Codex 两种 runtime 的新安装均保存实例自己的模型配置快照。
模型凭据通过现有连接引用，工作区与记忆独立；播放状态归客户端。
接入第二个软件时新增插件包与清单即可，运行协议继续使用已有 Gateway/MCP。
插件可通过 `observable_agents` 声明零个或多个可观测实例，由管理器校验并登记。
Console 使用插件领域的只读查询发现实例，复用任务、配置与 SSE；部署和服务健康扫描
仍只枚举仓库受管实例。登记契约见[插件规格](../../specs/external-software-plugins/spec.md#可观测-agent-登记)，
页面边界见[插件实例观测](observability.md#插件实例)。
生命周期规则见[插件规格](../../specs/external-software-plugins/spec.md)，操作见
[Live2D 安装](../guides/live2d.md#安装)。

## 任务运行四层观测

任务流按真实 Channel/Gateway/Application/Agent 交接分段，运行职责标记与配置 layer 分开。新增边界用成对 Started/Finished 及真实 trace/span，正文走有界详情与现有留存；准入且 run 建立后才归档平台输入，观测投影不进入业务 ingress 序列化/指纹。Agent 公开输出独立于投递保存，交换提交只报告实际结果；Codex 只标适配器可见范围，隐藏推理不采集。观测失败不能改变权限、执行或交付事实。规格见 `docs/reference/observability.md`。 Console 不再从旧事件名补造调用关联或回退读取 Gateway 业务状态库；任务流只消费当前四层观测版本。

## Owner 斜杠指令准入与生命周期

去除平台 envelope 后，用户正文去除前导空白并以 ASCII `/name` token 开头、后接空白或正文结束时才识别为斜杠指令；绝对路径、URL、`//name` 和正文中间的 slash 仍是普通输入。

除公开的 `/source` 外，管理指令只允许本轮认证 Gateway `Principal`、准入和身份激活共同确认的可信 Owner；统一门禁位于身份激活之后、资源 materialization 及 Session/Agent/模型/工具之前，群准入、昵称、历史回合或共享 session 不得提升权限。

`/help` 必须从当前 Bot 实际注册且启用的同一命令目录生成；`/state` 只投影当前会话和可信 runtime 绑定的当前 Bot systemd unit 的有界脱敏状态。

`/restart` 不接受目标或参数，只重启当前 Bot unit，不清理 workspace、journal、memory、persona、runtime resume 或 task/job 状态，也不操作外部 OneBot provider；仅在接受回复送达和指令 task 终态持久化后，才允许通过 Bot cgroup 外的 systemd transient unit 延迟执行，任何身份、投递、持久化、systemd、同实例 transient-unit 冲突或调度异常都失败关闭，禁止用进程内后台任务、`nohup` 或 `setsid` 降级，也不得把“请求已接受”描述为“重启已完成”。

timer 注册后的回执落盘失败只能 best-effort 停止 transient units；即使目标 generation 尚未变化也不得声称已撤销，因为 systemd manager 可能已经排队 restart。

## 任务诊断与 Gateway durable state 分层

只有经过 transport verification、identity 与 admission 的消息才能创建 `task_...` 并进入 Agent；拒绝只保留有界、无正文的 authorization decision receipt。Gateway SQLite 另行拥有 ingress、session、run、event cursor、outbox 与 delivery receipt，不能把 task JSON 当成平台投递事实。`job_...` 仍是后台长任务，Owner job 按 actor digest 位于受保护状态；群内 workspace 不可读取。Gateway 运行端持续写独立观测索引与任务正文，Console 只读查询分层配置快照、分页历史、阶段、指标和交付回执；正文按终态结束时间保留 30 天，活动及恢复任务不清理，摘要长期保留；禁止推进 generation、读取原始 ingress 或套用 legacy ACP 八层证据。无 run 关联键的准入审计只能作为实例审计；诊断写失败不改变权限或交付结果，历史缺记录与截断必须显示。

## ACP 是 Gateway client edge

`protocols/acp/server.py` 只映射 ACP 帧、session lifecycle、prompt/cancel 与 Gateway typed RPC；它不能 import 或重新拥有 Agent、QQ、BotSpec、authorization、workspace 或 task runtime。连接中断恢复使用原始 params/idempotency key、`runs.get` / `runs.latest` 与 `deliveries.get`，不得以新输入替代旧 run。

## 宿主定时任务

机器人宿主可按已保存的[定时计划](schedules.md)提交公共研究回合，并经原有 Channel outbox
向固定 QQ 群投递。该入口不构造平台入站事件，不授予 Owner；Console 只配置和观察。

## 微信 ClawBot 渠道

个人微信通过 `channels/weixin_ilink` 直接调用 iLink HTTPS 协议，不依赖 AstrBot、OpenClaw 或 NapCat。
每个实例只装配 QQ 或微信其中一个渠道，微信与 QQ 的工作区和 Gateway 状态分开。
微信首次启动通过认证的消息轮询建立连接，并把首批消息交给原有 durable ingress；
后续长轮询不等待完整 Agent 回合。稳定消息 ID 与内容指纹参与既有去重，批次受理或明确拒绝后才推进游标。

Gateway 只允许绑定本人单聊，角色按私有 Owner ID 配置采信，昵称不授予权限。
入站图片和文件先形成资源票据，准入后再下载和严格解密，图片复用已有内容校验推断实际格式。
回复上下文令牌按实例账号和会话存入私有渠道状态，不进入模型输入或公开观测。

微信文件回传按每次真实请求分别记录出站和回执，全部确认后工具才返回完整成功。
平台未返回消息 ID 时保持为空，不用客户端 ID 冒充；未知结果不自动重发，确认不代表已读。
当前只处理个人单聊文本、图片和文件；真实扫码与媒体往返需独立验收。


## QQ 官方机器人标准应用

Studio 的标准 QQ 应用复用 BotSpec → Host → Gateway → Channel → Agent 应用链路，
通过 `ApplicationManager.get/configure/check/start/stop` 管理，不需要生成独立运行引擎。
配置字段见 [channels.qq_official](configuration.md#channelsqq_official)。

- `configure` 支持需求的部分更新，空 AppSecret 保留已有凭据；运行中必须先停止再修改。
- `check` 只验证本地配置和聊天模型绑定，不访问 QQ，不代表凭据有效或真实收发成功。
- `start` / `stop` 使用每应用稳定的 Linux/WSL systemd 用户服务；重复启动不产生第二个实例。
  Studio 或浏览器关闭不会停止应用。当前依赖可用的用户级 systemd。
- `get` 区分 `process_state`、`channel.state/connected/error_code` 与
  `end_to_end_verified`。进程 active 时通过本机 Gateway 的只读 `channels.list` 查询渠道；
  Gateway token 只用于内部认证，不返回前端。状态不读原始日志，不回传 provider 原文。
- 凭据错误/API 拒绝会显示渠道错误码和检查 AppID、AppSecret、平台权限及网络的提示，
  不能只凭进程 active 判定可用。Gateway 不可达单独标为 `gateway_health_unavailable`。
  渠道 connected 仅表示 WebSocket 已连接，真实的模型调用和消息投递仍需测试账号验证，
  因此当前 `end_to_end_verified` 始终为 false。
- QQ 官方账号与 OneBot 数字 QQ 身份隔离。平台允许的成员仅以普通用户进入应用，
  不继承 OneBot 的白名单、Owner、Admin 或显示名权限。
- MVP 仅处理 C2C 与群 @ 文本。驱动只允许回复本进程观察到、仍在回复时限内的消息，
  无主动群发、附件发送或账号申请能力。

## 原生应用的 Studio 管理连接

Windows 原生宿主在既有 Gateway 上绑定 `studio-manager` 管理客户端，只有
`application.read` 与 `application.settings` scope。对应方法查询当前应用的观测和设置、
保存允许的模型方案或用户提示词；没有业务聊天、工具执行、进程控制或全局管理员权限。
宿主注入查询及设置服务，Gateway 只负责 typed RPC、身份、准入及原请求去重。
私有连接文件随后台启动更新，Studio 经 Windows 本机转接访问回环地址；离线不增加进程。
观测正文沿原索引按需获取，大正文使用短期传输快照分段，过期后重新读取，不形成新历史库。
