# 工具注册与扩展

新增工具或修改发现、权限和投影时阅读。模型发现与实际执行使用同一 ToolRegistry；域工具通过明确 provider catalog 装配。

MCP `ImageContent` 经过现有图像解码、大小和内容校验，保存为当前 actor 工作区的临时
`ResourceRef`，由 `ToolResult.images` 传递。文字回执只包含图片摘要与媒体信息，模型适配器
在请求边界读取并投影图片；Chat Completions/Responses 在完整工具回执批次之后附加不可信
图像资料，Codex 动态工具使用 `inputImage`。会话结束清理未改动的临时图片。交互式 MCP
操作传输失败返回结果未知，不能自动重放鼠标点击、输入等副作用。

## 部署机下载与桌面操作

选择 `workspace.read_write` 的应用可向 Owner 提供 `download_resource`。例如把文件直链发给 QQ，并说
“下载为手册.pdf，告诉我 SHA-256”。工具把完整文件发布到当前会话的 `downloads/手册.pdf`，返回相对路径、字节数和摘要。
可以提供来源给出的 `sha256` 做完整性校验。支持公网 HTTP(S) 直链，每跳重验地址，单次文件大小沿用回传预算（约 48 MiB）。
同名文件保留原内容。用户要求回传时，用 `send_files_to_user` 发送返回的路径并检查交付回执。

Windows 交互桌面由 [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) 提供。QQ 的
[MCP 绑定](../../bots/lingye-copilot-qq/mcp/servers.yaml) 已引用共享目录项 `windows-desktop`。
其他应用可以在自己的 MCP servers 文件中同样声明 `- ref: windows-desktop`。
在该应用的本机 `local.env` 设置 `AGENTSTRATA_WINDOWS_MCP_PYTHON`，值为已安装
`windows-mcp==0.8.8` 的原生 Windows Python 3.14 解释器绝对路径，见
[配置样例](../../bots/lingye-copilot-qq/local.env.example)。应用重新装配后生效。未设置时跳过此 provider。
WSL 宿主需要可用的 Windows interop，桌面进程需要在目标用户已登录的交互会话中运行。

例如“截一张主屏发给我”，Owner 的 Agent 可用 `desktop_ObservePrimary` 观察画面，
取回执中的 `images[].sha256` 调用 `save_tool_image`，再将返回的 `results/` 路径交给
`send_files_to_user`。仅用于判断界面的截图留在当前 actor 的临时目录。显式导出的图片属于当前会话普通文件，群聊中保存在该群的共享目录。
要操作界面时，先用 `desktop_Snapshot` 获取当前控件，再调用 `desktop_Click`、`desktop_Type` 等动作，并通过新快照核对效果。交互回执丢失后先重新观察。
既有 Playwright 网页读取继续使用 `browser_reader`，Windows 桌面和浏览器各有自己的观察范围。

## 图片阅读与输出设计

沿用[四层运行契约](../../specs/runtime-four-layer-definition/spec.md)。Application 交接已准入的原图，
Agent 按附件顺序标注“图 1、图 2”，Codex 和 LangGraph 在模型请求边界制作预览。图片回执标识来源原件；
用户选择的区域从校正方向后的原件裁出，坐标单位是原图像素。工具截图由当前 actor 的执行器按摘要解析。
读图、标注和文字卡片共用工具目录；标注和卡片输出 PNG 到当前会话 results/，调用方按需预览或交付。

QQ profile 已选择可复用的 `workspace.images`。对机器人说“把第 2 张图右下角的报错框出来发给我”，
Agent 用 `read_image(source="image:2")` 查看全图，传入 `box=[左,上,右,下]` 时从原图重新取样；
也可用普通工作区相对路径或已接收附件的逻辑路径（如 `attachments/inbound/…`）再次读取原图；Owner 可用 `sha256:摘要` 读取本会话已取得的工具截图。右边和下边不包含在区域内。回执包含方向校正后的原图尺寸、区域和实际预览尺寸。静态预览最长边
1280 像素、单图最多 512 KiB，保留透明度；动画取首帧。LangGraph 在同一回合的多步工具调用中按原图摘要复用预览，读取时仍核验原件。原图仍可通过原有交付工具发送。
`annotate_image` 在副本上画框和标签，`render_image_card` 将标题和多行标签、值排成 PNG。
两者返回普通文件路径，显式调用 `send_files_to_user` 后才能取得平台交付回执。中文渲染使用部署机的
Noto Sans CJK、思源黑体或系统中文字体；WSL 可使用 Windows 的微软雅黑。
QQ 引用消息时，Application 按账号、会话及原消息 ID 找到已接收的有序原图。没有显式引用时提供该会话最近一组；
显式引用没有匹配时提示缺失，不回退到另一条消息。当前附件与历史引用同时存在时先编号当前附件，提示中列出引用组内序号和对应
`image:N`。历史图按需读取，保留原件摘要；建立索引以前接收的附件仍可通过已知工作区路径打开。
一组中存在坏图时保留其位置说明，其他可解码的图沿用原编号。仅有坏图的请求返回读图错误。

长图全图回执的 `sections` 给出分段轴和总数。`read_image(source="image:1", section="last")` 直接从原图读末段；
也可以传从 1 开始的段号。沿长边每段最多 1280 像素，相邻段重叠；显式裁剪使用原有 `box` 参数。

桌面定位优先使用控件。需要像素点时，Owner 用 `desktop_ObservePrimary` 或按 `desktop_DisplayInventory` 的索引调用
`desktop_ObserveDisplay`，用 `read_image(source="view:图片名称")` 选择目标区域。将回执的 `view`、预览像素 `point` 和随后
再观察同一显示器所得的图片名称 `current_capture` 传给 `map_image_point`。它返回原图点；两次显示器物理边界一致且目标区域像素
相同时还返回虚拟桌面点，支持副屏负坐标。区域变化后返回 `screen_changed`，应在新快照上重新定位。坐标换算本身只读。

原图与模型预览分别保留身份，转换时回执中的 `model_view` 记录实际预览的 MIME、字节数和摘要。
设计参考 AstrBot 官方文档《图片处理》和《文转图》中的预览和模板渲染做法。模板由程序固定，模型只填内容。
验收覆盖多图选择、透明和旋转图片、小字局部、跨会话隔离、中文标注与卡片，以及交付后的字节一致性。

## Agent 能力装配与应用边界

工具装配、呈现、发现和使用是项目自有 Agent 能力，可以成为 Harness 候选的修改对象。
现有路径为 `ToolProvider → 所选 pack → ToolRegistry 快照 → ToolExecutor`；
[能力装配](../../src/chatcopilot/agent/capabilities/assembly.py)接收不可变 runtime/session 上下文，按 catalog 生成已有 provider，
不新增能力 DSL 或第二个工具注册中心。工具选择是否正确由执行轨迹与任务结果验证，注册成功不代表 Agent 已会使用。

平台协议、动作实现和平台专用状态留在桥接或应用侧，Agent 使用通用 ToolDef、参数和结果契约。
优化相似工具的呈现与发现时，仍需保持授权过滤、真实工具名、参数语义及执行回执；
外部工具实现保持不变的对照才能支持 Agent 侧能力改善的归因。外部适配器新增函数单独记为桥接扩展。
自有 Agent 的验收重点见 [Evaluation](evaluation.md#自有-agent-能力验收)。

## 当前公开领域

```text
external_tools/
├── career/             用户指定公司/岗位的情报、证据与 workspace-local 快照
├── codebase/           注册仓库的只读检索兼容入口
├── codex_cli/          Codex 命令构造与进程边界
├── dev/                受控文件、shell、代码任务与 adapter forge
├── feishu/             文档、表格、多维表格、Wiki、云盘检索与消息
├── mcp_admin/          已审阅 MCP catalog 的发现、批准和探针
├── repository_tasks/   LangGraph 的不提交仓库任务
├── unity_codebase/     Unity 项目只读检索与 Skill wrapper
├── web_fetch/          已知 URL 的静态读取
├── wiki/               私有本地 Markdown Wiki
├── windows_fs/         Windows / WSL 受限只读文件能力
└── shared/             ToolDef、进程、env 与服务辅助
```

## 工具按需披露

主 Agent 的完整工具集合仍由同一 ToolRegistry 快照、会话权限和 ToolExecutor 决定。`ToolDef.disclosure` 默认 `deferred`；交付、人格、记忆、Skill 读取、结果回读、统一搜索及委托工具显式 `direct`。LangGraph 直接提交基础工具 schema，其余通过 `tool_search`、`tool_describe`、`tool_call` 发现并单次调用；Codex 复用 App Server `deferLoading`。桥接调用不会授予新权限，实际执行、结果过滤和审计仍使用原工具名。细节和验收见[按需披露规格](../../specs/tool-progressive-disclosure/spec.md)。

LangGraph 优先处理精确工具名、别名和 pack 查找。一般需求先比较完整词项覆盖和覆盖数，再使用原有名称、别名、pack、简介的字段权重，补充顶层输入参数名的命中数，并按工具名稳定排序。
组合需求因此可优先找到同时覆盖各项要求的能力，部分参数命中不会压过完整覆盖；参数名取自当前输入 schema。
排序只影响已经授权的目录，执行前仍读取实际 schema，并由 ToolExecutor 检查权限与参数。

目录查询和业务执行分别计费：查询的成功与失败均不改变业务失败累计，也不占用业务工具调用次数，查询错误仍保留回执并受模型迭代和时间约束；实际业务成功恢复失败预算。

## Tool pack

`tool_packs/catalog.py` 是静态 catalog。Entry 可以声明：

- structured policy module 和 builder；
- 一个显式 `ToolProvider` 模块；
- 可选通用 HTTP route module。

`contracts.tool_packs.ToolPackEntry` 不携带领域专用后端字段。BotSpec 只选择 pack id，
Agent 工具发现统一走 `agent/tools/registry`。builtin 与 external provider 都通过
`ToolProvider.packs` 声明自己拥有的完整 `ToolDef`；catalog 不复制精确工具名。一个 provider
可以拥有多个 pack，但每个 pack 只允许一个 provider，重复 pack 或工具名在注册阶段失败关闭。
MCP、搜索、委托、人格与 session-local 工具在会话装配时使用同一 provider 契约注册，不维护
第二条列表拼接路径。

Console 通过 `component_catalog.iter_tool_pack_tools()` 读取同一 provider 投影，不自行维护
工具名映射。新增或调整 pack 后运行：

```bash
python scripts/check_component_catalog.py --json
```

门禁会拒绝缺失 provider、重复 pack 或工具、跨 provider 冲突、无效 tool-pack policy、
handler 签名、权限或 JSON schema 异常，以及 MCP、subagent、workflow 之间的静态工具名冲突。仓库门禁严格读取
packaged MCP catalog，拒绝运行时宽容读取会跳过的损坏记录或重复 ID；它不执行 handler，
也不连接远端 MCP。

## 三入口分层

大型领域按以下方向组织：

```text
ToolDef spec / CLI / HTTP route
             ↓
          Service
             ↓
       modules / clients
```

- `spec.py`：声明 ToolDef、参数 schema 和结果格式。
- `service.py`：领域动作的唯一门面。
- `cmd.py` / `cli.py`：命令行解析与退出码。
- `modules/`：远端 client、解析和领域实现。
- HTTP route：只处理协议、鉴权和 service 调用，不复制业务逻辑。

小型只读领域可以保持扁平结构，但仍需遵守依赖方向。

## 通用 Feishu 能力

公开 pack 为 `feishu.document`、`feishu.sheet`、`feishu.bitable`、`feishu.wiki` 和
`feishu.messaging`。它们使用应用身份：需要 App ID、App Secret，并要求目标资源已
授权给应用；不要求用户 OAuth。

底层命令执行复用 `external_tools/shared/lark_cli.py`，负责隔离 HOME、认证错误分类、
OpenAPI 响应检查与通用 GET 逃生门。源代码、示例和测试不得包含真实 tenant、文档
标识或稳定账号。

## 职业情报

`career.intelligence` 保留 watchlist、岗位快照、证据等级、薪资样本和 JD 分析，但
默认关注公司为空。用户必须指定公司或岗位；显式目标命中经过审阅的公开 provider
时，可以读取公开招聘接口或生成限定官方站点的降级检索。未配置专用 provider 时
返回 `fallback_query`，由统一搜索入口查找官方职位详情，再通过 ingest 工具写入
当前 workspace 的 SQLite 数据库。

已知 provider 会校验 fallback 岗位的官方域名和详情页形态；接口失败或只有招聘
入口页时不会伪造完整快照，也不会推进“疑似下线”计数。provider catalog 只表达
能力，不表达用户偏好。

公开夹具使用中性公司、城市和保留示例域名。

## 第三方资源边界

公开版本不自动下载或安装 MCP/Skill：

- `discover_mcp_server` 只读查询内置 catalog 与官方 Registry。
- `approve_mcp_server` 只启用仓库内已审阅条目。
- `probe_mcp_server` 只对已绑定服务执行 initialize 与 list_tools，不调用远端工具。
- 其他资源由维护者审阅源码、许可证、启动命令、secret 和远端写行为后手工接入。

## 新增领域

1. 在 `external_tools/<domain>/` 建立清晰的 spec/service/module 边界。
2. 在 `tool_packs/catalog.py` 注册静态 entry，由对应 `ToolProvider.packs` 声明完整工具定义，不在 catalog 重复维护工具名清单。
3. 通过 `shared.tool_spec` 或 contracts 构造 ToolDef/HandlerResult。
4. 在需要的 BotSpec 中显式选择 pack。
5. 增加单元测试、架构检查和用户文档。
6. 架构或公共契约变化先创建或更新 `specs/<id>/spec.md`。
7. 运行 `scripts/check_component_catalog.py`，确认没有未分配或跨 surface 冲突。

## 统一访问声明

ToolDef 使用 `access="owner" | "member"`，默认 Owner；公共查询和当前会话基础工具显式声明 member。
`workspace.read_write` 提供 `write_workspace_file`，可写入或删除当前会话普通文本文件；
人格、记忆、任务、后端状态仍不能通过普通文件工具修改。
`read_text_head` 支持字节 `offset` 与单页 `kb`（默认 4、最多 512 KiB），返回 `next_offset` 供连续分页；从返回的偏移继续读取不会拆坏 UTF-8 字符。分页仍只访问当前允许的普通文件，不能扩大工作区或读取受保护状态。
旧最低角色、工具名称特判与 Backend 路由权限不再参与业务授权。可见性和执行复检使用同一规则，
Admin 与 User 均为成员。ToolContext 保留可信调用者及 ExecutionScope，委托不能提升角色。
文件与命令必须使用宿主绑定资源，能力装配和输入校验不能冒充权限不足。

`persona.control` 的操作策略经唯一 PromptPlan 注入，正文生成与提交走原人格工具和状态服务。
详细契约见 [运行权限规格](identity-resources.md)。

## 源码入口

- [src/chatcopilot/tool_packs/catalog.py](../../src/chatcopilot/tool_packs/catalog.py)
- [src/chatcopilot/agent/tools/registry.py](../../src/chatcopilot/agent/tools/registry.py)
- [src/chatcopilot/external_tools](../../src/chatcopilot/external_tools)
- [src/chatcopilot/contracts/tools.py](../../src/chatcopilot/contracts/tools.py)

## External tools 禁止 import

`chatcopilot.agent.*` / `chatcopilot.botspec.*` / `chatcopilot.middleware.*` / `chatcopilot.platforms.*`；共享工具契约从 `chatcopilot.contracts`、`chatcopilot.core` 或 `external_tools/shared` re-export 取。

## 工具发现统一走 `agent/tools/registry`

- **工具发现统一走 `agent/tools/registry`**；具体工具包 catalog 位于 `tool_packs/catalog.py`，只把 pack id 映射到显式 `ToolProvider` 模块，不再复制工具名。领域 provider 自己声明 pack 与完整 `ToolDef`；静态、MCP、搜索、委托、人格和 session-local 工具均注册到同一个 `ToolRegistry`，Agent 与 Console 消费同源快照。重复 provider、pack、tool，缺失 provider，非法 schema 或旧 handler 签名都在物化阶段失败关闭。`scripts/check_component_catalog.py` 验证 pack、feature、MCP、subagent、workflow 和跨 surface 工具名一致性。`contracts.tool_packs` 只保留 DTO；控制台和控制面只读 `component_catalog`，不直接 import `agent.subagents.*` 或 `botspec.registry`；BotSpec 只声明 `tools.packs`，不让 Agent 层 import BotSpec 或中间件类型。`playbooks.reader` 在 runtime 物化时闭包绑定当前 Bot 的不可变 Skill 索引，不得恢复进程级可变 Skill registry。

## 职业情报 provider 不是关注列表

`career.intelligence` 的默认 watchlist 必须为空；只有用户显式目标或 workspace-local watchlist 才能触发查询。 经过审阅的公开 provider 只作为能力目录：直接源仅读取公开招聘端点，失败时返回结构化 research fallback；已知公司 fallback 写入必须校验官方域名和职位详情页，禁止把稳定 tenant 招聘端点、个人目标或社区/搜索页固化为官方岗位。

## Codebase (legacy)

`external_tools/codebase/` 中 `codebase.read` 只读检索仍可用；`codebase.change` 已从工具包 catalog 移除，托管写入流程由 dev tools 替代。

无 ripgrep 时，后备搜索在进入 `deny_globs` 禁止的子树前剪枝，避免遍历已排除的依赖目录；文件筛选和符号链接边界保持不变。当前 QQ Bot 的源码检索排除 `.worktrees` 和 `.cache`，只索引当前仓库，历史工作树需单独注册。
