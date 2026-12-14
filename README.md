# session-dns

给同一台机器上的 agent 会话起一个稳定的名字，例如 `room/lead`、`room/backend`。房间绑定工作目录。切换窗口后，用 `whoami` 看队友和交接信息，用 `check-scope` 核对任务范围，用 `checkin` 记录里程碑和交接。

| 组件 | 职责 |
| --- | --- |
| `session-dns` | 管理本机房间、别名、范围和签到，协调派活、排队投递和等待。用 SQLite 保存登记和投递回执。 |
| `codex-bridge`、`dsh-bridge` | 本仓内置。分别连接 Codex App Server 和 DSH 宿主插件，创建会话并在回合边界排队投递。 |
| `session-view` | 提供跨会话历史读取、搜索和发现。由姐妹仓库 [Waystone](https://github.com/Lastprismer/waystone) 的 `items/skill/session-view/` 提供。 |

## 快速上手

房间、别名和签到只需要 Python 3.9+ 标准库。从本仓根目录将命令加入 `PATH`。以下示例在有会话身份的 agy、Codex、DSH 或 Claude Code 终端里运行。

```sh
export PATH="$PWD/bin:$PATH"
session-dns group create demo --scope "$PWD"
session-dns join demo/lead self --role 协调
session-dns whoami
session-dns check-scope --path "$PWD/src" --json
session-dns checkin "已确认本轮范围" --handoff "后端可以开始实现"
```

现有会话可以用完整原生 ID 登记。普通终端可用 `--self HARNESS:ID` 指明调用者。多个会话身份环境变量同时存在时也要显式指定。要用独立注册库试用，先把 `SESSION_DNS_DB` 指向一个单独的 SQLite 路径。

## 启用投递与历史查阅

两个 bridge 使用 Node.js 内置模块，已用 Node.js 24 验证，无需 `npm install`。在本仓根目录将两个启动器加入 `PATH`。

```sh
export PATH="$PWD/bridges/codex-bridge/bin:$PWD/bridges/dsh-bridge/bin:$PATH"
codex-bridge --help
dsh-bridge --help
```

也可以用 `SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE` 指向各自启动器的绝对路径。本仓的启动器从 `PATH` 查找 `node`。通过 Waystone 分发时，启动器使用目标配置生成的绝对 Node 路径。

- **Codex** 使用支持排队 RPC 的本机 App Server。默认 socket 是 `$CODEX_HOME/app-server-control/app-server-control.sock`，未设 `CODEX_HOME` 时目录是 `~/.codex`。使用默认 socket 时，`session-dns` 不向 bridge 传 `--socket`，bridge 在连接失败后会尝试从 `PATH` 调用 `codex` 启动受管 daemon，也可以先运行 `codex app-server daemon start`。受管 daemon 使用自己固定的 Codex 包，CLI 升级后它可能比 CLI 旧。bridge 调用失败且 daemon 版本低于 CLI 时，`session-dns` 在没有回合运行的前提下执行 `codex app-server daemon update --from-cli --yes` 并重试一次；不能自动修复时，错误信息给出原因和手动命令。设置了 `SESSION_DNS_CODEX_SOCKET` 时沿用所选 socket，需要自行确保它已在监听，也不做上述更新。命令用到默认 socket 上的 App Server 后，`session-dns` 用 `codex app-server daemon version` 核对一次正在运行的服务。它比 CLI 旧，或不是 `codex app-server daemon` 启动的（例如另一个客户端自己运行了 `codex app-server --listen unix://`），结果后多一行 `Warning:`（出错时写到 stderr，`--json` 时为 `advice` 字段），写明补救命令。这样的服务不会被自动更新，`session-dns` 也不会停止或重启它，因为可能还有别的客户端连着。回合以失败结束时，`ask` 的结果和完成通知写出 App Server 给的原因，例如 `modelNotFound`。
- **DSH** 需要在本机 Desktop 或 Web 宿主注册 Cordis 插件并重启宿主。用 `dsh-bridge health --json` 核对插件在线。 [宿主插件接入指南](bridges/dsh-bridge/INSTALL.md)
- **历史查阅** 可在 [Waystone](https://github.com/Lastprismer/waystone) 配好本机目标，然后用 `python3 script/waystone.py apply --target laptop --item skill:session-view` 安装 `session-view`。使用目标配置中的实际名称。让命令出现在 `PATH`，或设置 `SESSION_DNS_SESSION_VIEW` 为安装后的命令绝对路径。

房间登记完成且 Codex App Server 在线后，以下命令可创建真实会话并派活。DSH 宿主在线时，可用 `spawn --harness dsh` 创建 DSH 会话。

```sh
session-dns spawn demo/reviewer --cwd "$PWD" --role 审阅 --prompt '检查 README 的快速上手步骤'
session-dns send demo/reviewer --task '请汇总审阅结果' --idempotency-key demo-review-summary
session-dns wait demo/reviewer --timeout 120
session-dns read demo/reviewer --last 2
session-dns dispatches
```

要了解另一个会话做了什么，不论它是 Codex、DSH、Kimi、AGY 还是 Claude Code，都用同一套读法：`session-dns read REF --outline` 每条消息一行（序号、时间、角色、字数、预览），`--first 2` 读原始请求，`--from INDEX --count N` 读提纲里的某一段，`--pages K` 一次取多页。Claude Code 会话跨过上下文压缩从真正的第一条消息读起，每次压缩是一行，正文是压缩摘要，`--compactions` 只列这些行。页被截断时末行是 `Next: session-dns read …`，原样运行即得下一页；`MACHINE:REF` 读其他机器上的会话，续页命令保留机器前缀。工具调用和子代理请用 `session-view`。

一次性联系未登记的本机会话，可用 `session-dns send "codex:$thread_id" --task '请汇总审阅结果'` 或 `session-dns send "dsh:$session_id" --task-file task.md`。也接受 `codex://threads/<UUID>` 和 `agy:<UUID>`。若 ID 已登记到房间，仍按登记关系校验跨组发送。

## 信箱、派生关系与完工通知

每条消息都写入注册库，归属于发送时解析出的原生身份 `(host, harness, native_id)`。收件人按 `whoami` 的方式识别自己，因此改别名、换房间不影响信箱，被 `--replace` 顶替的旧别名也不会把信件交给新会话。

- **两种投递形式**：`inline` 沿用原有做法，把全文排进目标队列。`wake` 先把正文存进信箱，只向目标投递一行提示：``[session-dns] N new message(s) from SENDER. Run `session-dns check` to read and handle them.``。提示依次尝试目标 harness 的原生队列和能定位该会话的宿主（见下节）；都没有时状态为 `stored`，等收件人自己运行 `check`。
- **自动选择**：`send` 默认 `--form auto`。目标支持排队、正文不超过 4000 个字符且没有未读的 `wake` 信件时用 `inline`，否则用 `wake`。不能排队的目标（如 Claude Code）只要有宿主能定位，`task` 也能经宿主送达；既不能排队也没有宿主可以唤醒时，`task` 仍报 `unsupported_send`，可显式加 `--form wake` 留信；`question` 和系统生成的回复、汇报直接留信。
- **安静的便条**：`--kind note` 从不提示、从不开启回合，总是存为 `form=wake`、`stored`，计入 `unread`，收件人下次 `check` 时读到。不需要对方处理的近况用 `note`，需要回答或处理的用 `question` 或 `task`。
- **合并提示**：目标已有提示送达但仍未读的信件时，新的 `wake` 信件只入库不再提示，加 `--rewake` 强制再提示一次。`nudge REF` 为有未读信件的目标补发提示。
- **收信与回复**：`check` 返回调用者未读的 `wake` 信件并标为已读，`--peek` 只看不标；`check --brief` 每封一行只列信头，`check --id ID` 只读并标记那一封。`send @ROOM` 或 `send @ROOM:ROLE` 给房间（或某个角色）每人一封便条，任务和问题须显式写 `--kind`。每条信件附带回复命令。`reply ID TEXT` 把回复发给原发件人，不需要 `--cross-group`。`inbox` 列出收件或 `--sent` 发件，不改变已读状态。
- **派生关系**：`spawn` 记录由哪个成员拉起，`tree` 按这一关系显示活动成员的树。
- **完工通知**：子会话用 `report --done '<摘要>'` 或 `--failed` 签到并通知交给它工作的会话：依次是 `--to`（或 `--to parent`）、最新一条还没汇报过的任务的发件人（spawn 的首条任务有上级时算上级的）、最新一条没回答的问题的发件人、上级；收件人不是上级时上级另收到一行便条，谁都没有时汇报只记下、不算失败。有身份的会话发出的 `inline` 任务（包括 `spawn` 的首条任务）开头带一行说明消息 ID、发件人、回复命令和汇报命令。`spawn` 在调用者有身份时默认 `--notify`，`send --notify` 需显式开启，`reply` 回答自己拉起的会话的问题或汇报时默认开启：命令返回后由一个脱离终端的监督进程等待目标停下，若目标没有用 `report` 汇报或回复这条消息，就给发件人留一封 `settled` 信件，写明谁停了、观察到的状态、消息是否仍未读和最后一条可见消息（无论由 harness 还是前端判定结束）。harness 不能报告实时状态时（如 Claude Code），监督进程改为通过显示该会话的 Herdr 窗格或 Orca 终端观察。无法观察时只发一封信说明无法观察、不会再有停下通知以及如何自己查看；目标停在审批或问题时发一封提醒后继续观察。投递结果不明时监督进程照样启动；`--wait` 只在真正看到结束时才不再启动监督进程。监督进程的日志在注册库同目录的 `watch/` 下。

- **Codex 未读标记**：session-dns 开启的回合正常结束后，经 Codex App Server 把线程标为已读；主人开启的、失败的、仍在运行或等待回答的回合保持未读。`wait` 和监督进程自己标记，其余投递由每个目标一个的后台进程跟到回合结束再标（日志 `watch/read-*.log`）。`mark-read REF` 手动按同样规则标记，`SESSION_DNS_MARK_READ=0` 全部关闭。细节见 [宿主与模型](skill/references/harnesses.md)。

session-dns 仍只在回合边界排队，不打断正在运行的回合。

## 前端宿主：Claude Code 收件箱、Herdr 与 Orca

有些会话没有原生队列，但显示在终端前端里，或有自己的收件通道。session-dns 内置三个宿主，按以下顺序尝试。Herdr 和 Orca 在找到可执行文件时默认启用，Claude Code 收件箱默认关闭：

- **Claude Code 收件箱**（`claude-inbox`，需在 `SESSION_DNS_HOSTS` 中写明才启用，例如 `SESSION_DNS_HOSTS=claude-inbox,herdr,orca`）：Claude Code 给每个会话一个接收其他会话消息的 Unix socket，并以 `CLAUDE_CODE_MESSAGING_SOCKET` 告诉会话自己的进程。默认关闭的原因：Claude Code 会把来源未声明权限模式的消息扣下等它的用户批准，除非接收会话自己的设置接受来自其他会话的消息（`crossSessionInbound`）；这由用户在 Claude Code 里决定，session-dns 从不修改这项设置，也不为发送方声明权限模式。此时写入成功，模型却什么也没收到，而批准对话框会打断那个终端前的人。启用该宿主且接收会话的设置接受这类消息时，空闲会话开始新回合，忙碌会话在工具调用之间读到提示。启用后，Claude Code 会话运行带身份的命令时只记录这个 socket 路径，不读取、不保存同族的令牌等其他变量；未启用时什么都不记录。提示以一行 JSON 写入该 socket，Claude Code 不返回回执，因此状态 `queued` 只表示已写入 socket（回执带 `"receipt": "none"`）。这是 Claude Code 未公开的接口，任何失败都视为找不到会话并交给下一个宿主；连接被拒或 socket 已不存在时同时删除记录。

- **Herdr**（`herdr`，或 `SESSION_DNS_HERDR` 指定的路径）：在所有运行中的 Herdr 会话里按 agent 会话 ID 找到对应窗格。agent 空闲时用 `herdr agent prompt` 键入一行提示；agent 正在工作、状态未知或停在确认对话框时不键入。每次命令后还会给窗格写上 `dns`、`unread`（如 `2 new`）、`parent` 元数据。
- **Orca**（`orca`，或 `SESSION_DNS_ORCA`）：Orca CLI 无法按会话 ID 查找终端，只能使用会话自己记录的 `ORCA_TERMINAL_HANDLE`。先等终端空闲最多 3 秒，再发送提示并等待提交；Orca 只确认收到输入时结果为 `unknown`，session-dns 不会自行重发。

`spawn --harness claude|codex --front herdr` 不建无界面会话，而在 Herdr 里开一个窗格运行交互的 Claude Code 或 Codex，人可以看着并随时接手：每个房间一个工作区（标签为房间名），每个成员一个标签页（标签为别名），都不抢焦点。Claude Code 用 `--session-id` 预先定下会话 ID；Codex 不能预定，session-dns 先建好线程（Codex CLI 的一个临时 App Server，建完即停），再在窗格里 `codex resume <ID> --no-daemon` 续上。登记成员并把窗格记为它的位置（标为 spawn 打开），之后首条任务和其他信件都按上面的 Herdr 规则送达；窗格还显示该会话时，Codex 线程也不经适配器排队回合，窗格关掉后才回到普通 Codex 线程的投递。agy 新会话的 ID 无法预定，Herdr 也不能可靠地报出，因此拒绝（`unsupported_front`）。启动停在文件夹信任等提示时报 `front_not_ready` 并指出窗格，不替人确认，也不登记。

提示只在 agent 空闲时键入终端。所有能定位目标的宿主都回答忙时，信件保持 `stored`，并为该目标启动一个后台唤醒进程：每隔几秒重试，送达一次提示后退出；目标已没有待提示的未读信件或等满 6 小时也会退出。同一目标只有一个唤醒进程，日志在注册库同目录的 `watch/` 下。

带调用者身份运行的命令会尽力记录前端注入的位置变量：Herdr 的 `HERDR_PANE_ID`、`HERDR_WORKSPACE_ID`、`HERDR_TAB_ID` 和 `HERDR_SESSION`，Orca 的 `ORCA_TERMINAL_HANDLE`、`ORCA_PANE_KEY` 和 `ORCA_WORKTREE_ID`。只读命令和显式 `--self` 不记录。Herdr 记录的窗格只作线索，仍须与实时快照中的 agent 吻合。

不在 Herdr / Orca 中的 Claude Code 会话可以用 Claude Code 的 Stop hook 收到提示：在 `settings.json` 的 `"hooks"` 下加 `"Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]`（没有安装 session-dns 的机器上也不出错）。回合结束时有新信件就拦下这次停止，把提示行交给会话，同一批信件只提示一次。hook 放行时回合真正结束，会话已读而没有回答的任务和问题随之不再算在途。没有提交提示时的 hook：那时的提示可能被本回合忽略，而每个回合都以 Stop 结束。发给这类会话的信件回执写 `stored; the recipient reads it at its next turn end or check`。

某个宿主送达失败时，下一个能定位目标的宿主接着尝试；都没送达时信件留待 `check`。harness 的队列拒绝提示时（例如终端界面占着 Codex 线程），同样改由前端宿主键入，都不显示时由后台唤醒进程稍后再试；被拒绝的全文改存为信件，回复和汇报不会因此丢失。同一批未读信件再次提示（`nudge`、`--rewake`、后台唤醒）时，提示行末尾带序号 `(notice #N)`，因为 Claude Code 会丢弃短时间内重复的相同消息。

`SESSION_DNS_HOSTS` 控制启用哪些宿主：未设置时为已安装的 `herdr`、`orca`，空值停用，逗号分隔的名称按顺序选择，`claude-inbox` 只在这里写明时使用。

`tree` 的每个节点显示 `shown`（前端名加窗格或终端）和未读数，末行提示用 `session-dns read <ref> --outline` 看某个节点的提纲，再用 `--first N` 或 `--from INDEX` 读。`tree --watch [SECONDS]`（默认 3 秒）原地重绘直到按 Ctrl-C，不经过分页器，可在普通终端或弹出窗格中使用，也可与 `--live` 合用。

`tree --subagents` 在每个本机成员下列出它拉起的子代理以及子代理再拉起的子代理（Claude Code 的 `subagents/agent-*.jsonl`，Codex 状态库里的派生线程，agy 会话摘要库里的子会话），只读宿主自己的记录：名称、类型、模型、`running`/`done`/`unknown` 状态、层数和最后一段文字，最多 20 个。子代理不是成员，不能发消息。不加这个选项时不读任何额外记录。

## 团队

`spawn --worktree` 让成员在自己的 git worktree 和分支（`<room>/<alias>`）里工作；`--role worker|principal|secretary|reviewer|root` 自动附上该角色的章程，`session-dns charter` 随时重读。`staff MANIFEST` 按一份 JSON 清单一次建好多层团队（principal、各 harness 的 worker、独立的 secretary），可重复运行；`digest @ROOM` 给出只读的证据包（谁在等谁、谁停滞、哪些汇报有可核对的文件或提交）；`audit ROOM` 写下证据包，在秘书别名上新开一个会话按合约审计并写 `report.md`。何时审计由你安排。做法见 [团队](skill/references/teams.md)。

## 其他机器

session-dns 没有服务器，也没有常驻进程。每台机器保留自己的注册库，用自己的路由（harness 队列、宿主）投递给本机会话。到另一台机器的方式是经系统 `ssh` 在那里运行 `session-dns`，因此 `~/.ssh/config` 里的用户、密钥、`ProxyJump` 跳板链和连接复用原样生效，多跳只是 ssh 配置，不需要 session-dns 做任何事。ssh 以 `BatchMode=yes` 运行，从不提示输入，session-dns 也从不修改 ssh 配置。

另一台机器上需要有本版本的 `session-dns`，以及 `machine add` 给出的启动命令（默认 `session-dns`，可用 `--command` 指定）。用 `machine check NAME` 确认可达，它记录对方报告的主机名、schema 版本，并列出对方缺少的功能。

- **地址**：`MACHINE:房间/别名` 和 `MACHINE:harness:原生ID`。第一段是已登记的机器名时为远程地址，本地地址不变。
- **发出**：`send MACHINE:REF` 先在本地记一行，再在对方运行 `send`，正文经 stdin 传递，幂等键相同。对方以外来身份（本机主机名加会话）存信并按自己的路由投递。ssh 没能运行命令时状态为 `failed`，命令开始后超时为 `unknown`；用同一个 `--idempotency-key` 重试两边都只投递一次。远程目标不支持 `--wait`。
- **在那里新建**：`spawn MACHINE:房间/别名 --harness H --prompt|--task-file ...` 请那台机器的 `session-dns spawn` 新建、登记会话并存首条任务（含 `--front herdr`，用那里的 Herdr），那台机器按自己的房间范围、`--cwd` 和信任提示决定。首条任务的发件人是本机调用者，所以新会话的 `reply` 和不带 `--to` 的 `report` 经发件箱和跟进进程回到本机；本机按远程 `send` 记录和跟进这条投递，必须给首条任务，不支持 `--wait`。用同一个 `--idempotency-key` 重试只建一个会话。
- **收信显示**：对方把外来发件人显示为 `机器名:别名`（来源主机是对方登记的机器时），否则显示为 `来源主机:harness:原生ID`，`check` 照常给出回复命令。
- **发起方拉取**：能开 ssh 的一方才主动连接。发给外来身份的信件（回复、`report --to 来源主机:harness:原生ID`）在对方存为 `stored`，等在发件箱里；对方登记了本机时先经 ssh 直接送回，ssh 连不上时同样留在发件箱。发起方用 `sync [MACHINE...]`（默认所有登记的机器）取回，导入为本机收件人的 `wake` 信件并按本机路由提示，然后确认；重复导入不产生新信件。回复导入的信件会自动经 ssh 送回。
- **跟进**：调用者有身份时，远程 `send` 默认启动后台跟进进程（`--no-notify` 关闭）。每台机器一个，每 15 秒用一次 ssh 拉取对方发件箱并读取目标实时状态。目标汇报 `done`/`failed`、连续两轮处于停止状态（此时在本机写一封 `settled` 信件）、超过 24 小时或连续 20 次 ssh 失败（写一封状态为 `unreachable` 的 `settled` 信件）时结束该投递。日志在 `watch/machine-<名称>.log`。
- **查看**：`on MACHINE -- COMMAND ...` 在对方运行只读命令并原样输出，只允许 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches`、`inbox`。`read MACHINE:REF` 和 `search MACHINE:REF QUERY` 走同一条路径，`Next:` 续页命令保留 `MACHINE:` 前缀，可在本机原样运行。本机 `tree` 把会话发往其他机器的目标列为叶子。

限制：对方不能主动推送，信件只在发起方 `sync` 或跟进进程拉取时到达。需要交互登录的跳板机，要先有一条已打开的复用连接（`ControlMaster`）。

`tree --live` 的每个本机节点还带 `project`（最近的文件夹、git 分支、仓库名，以及会话开始时的文件夹 `home` 和它的仓库名 `home_repo`，换目录也不变，用来按项目分组）和 `open`（怎样回到这个会话：Claude 桌面 App 或 Codex Desktop 的链接、Herdr 窗格，或说明为什么不能）。`session-dns open REF` 照此把会话带到眼前，`--print` 只说要做什么。Claude 桌面 App 的会话由 App 自己的会话记录（`cliSessionId`）对应到 `claude://claude.ai/epitaxy/local_<ID>`，只读不写；Codex 线程只有由 App Server 客户端开出（rollout 的 `source` 为 `vscode`）时才给 `codex://threads/<ID>`。

## 命令速查

| 操作 | 用法 |
| --- | --- |
| 房间 | `group create NAME --scope DIR`、`group update NAME --scope DIR`、`group show NAME`、`group list [--archived]`、`group archive NAME` |
| 发现与登记 | `suggest [QUERY] [--cwd DIR] [--include-subagents] [--timeout SECONDS]`、`join GROUP/ALIAS [self\|HARNESS:ID] [--scope DIR] [--replace] [--move]`、`leave [REF]` |
| 身份与状态 | `whoami [--live]`、`status [REF\|@GROUP] [--live]`、`checkin NOTE [--handoff TEXT]` |
| 核对范围 | `check-scope --path PATH [PATH ...]`、`check-scope --text TEXT`，两种输入可合用 |
| 查阅 | `resolve REF`、`read REF [--outline\|--compactions\|--first N\|--from INDEX [--count N]\|--last N] [--pages K] [--budget-chars N]`、`search REF QUERY`、`search @GROUP QUERY`。`REF` 可写成 `MACHINE:REF` 读其他机器上的会话。截断页末行是 `Next: session-dns read …`，原样运行即得下一页 |
| 创建 | `spawn GROUP/ALIAS [--harness codex\|dsh\|agy\|claude] [--name TITLE] [--cwd DIR] [--model MODEL] [--effort LEVEL] [--prompt TEXT\|--task-file FILE] [--worktree [PATH] [--base REV]] [--charter NAME\|none\|--charter-file FILE]` |
| 团队 | `staff MANIFEST\|- [--dry-run] [--jobs N]`、`staff --template`、`digest REF\|@GROUP [--since TIME] [--out FILE]`、`audit GROUP [--wait] [--dry-run]`、`charter [REF]`、`parent REF PARENT\|--none`、`parent @GROUP PARENT\|--none [--from REF] [--dry-run]`（把团队整体换到另一个成员之下） |
| 投递 | `send REF TEXT`、`send @GROUP[:ROLE] TEXT`、`send REF --task TEXT`、`send REF -` 从 stdin 读、`send REF --task-file FILE`。可加 `--idempotency-key KEY`、`--cross-group`、`--wait`、`--form auto\|inline\|wake`、`--kind task\|note\|question`、`--rewake`、`--notify`；`nudge REF` 补发提示 |
| 信箱 | `check [--peek]`、`check --brief`、`check --id ID`、`inbox [--sent] [--all] [--limit N]`、`reply ID TEXT\|--task-file FILE\|-` |
| 派生与汇报 | `tree [REF\|@GROUP] [--live] [--subagents] [--watch [SECONDS]]`、`open REF [--print]`、`report --done\|--failed SUMMARY [--handoff TEXT] [--to REF\|parent]`、`spawn ... [--notify\|--no-notify]` |
| 等待 | `wait REF [REF ...] [--all\|--any]`、`wait @GROUP`。支持原生 ID |
| 已读 | `mark-read REF [REF ...]`、`mark-read @GROUP`：session-dns 开启的未读回合都已完成时把 Codex 线程标为已读 |
| 对账 | `dispatches`、`group show NAME`、`spawn-cancel GROUP/ALIAS --token TOKEN` |
| MCP | `mcp` 在标准输入输出上提供这些命令作为 MCP 工具，`mcp --listen 127.0.0.1:PORT` 是带令牌的本机 HTTP 服务。[说明](docs/mcp.md) |
| 其他机器 | `machine add NAME --ssh DEST [--command CMD]`、`machine list`、`machine remove NAME`、`machine check NAME`、`send MACHINE:REF ... [--no-notify]`、`sync [MACHINE ...]`、`on MACHINE -- COMMAND ...`、`version` |

`session-dns --help` 先列出日常的八条命令（`send`、`check`、`reply`、`spawn`、`report`、`wait`、`read`、`whoami`），它们各自的 `--help` 附有例子；`send`、`spawn`、`wait` 的文本输出末行 `Next:` 给出下一步命令。`--json`、`--self`、`--db`、`--host` 可放在命令前后。范围判定成功时四种 verdict 的退出码都是 0，自动化应检查 JSON 的 `verdict`，仅在 `match` 时继续。操作失败返回 1，参数错误返回 2。

`suggest` 的会话发现默认共用 15 秒。即使某次查找失败，仍以退出码 0 返回匹配的房间和已获得的候选。脚本可通过 `discovery_complete`、`warnings` 与 `truncated` 区分完整结果、失败步骤和截断页。

`suggest` 沿用 `session-view find` 的默认发现规则。支持子代理过滤的版本默认在宽泛查找中隐藏已识别的子代理。要同时发现子代理，加 `--include-subagents`。按完整 ID 查找仍可以命中未登记的子代理。

## 配置、Skill 与分发

默认数据库为 `~/.local/share/session-dns/registry.sqlite3`。`SESSION_DNS_HOSTS` 用逗号分隔启用的宿主（`claude-inbox`、`herdr`、`orca`），空值表示停用，未设置时启用已安装的 `herdr`、`orca`，`claude-inbox` 须写明才启用；`SESSION_DNS_SSH` 指定 ssh 可执行文件；`SESSION_DNS_HELPER_INTERVAL` 调小后台进程的轮询间隔，供测试使用；`SESSION_DNS_MARK_READ=0` 关闭 Codex 未读标记的清除；`SESSION_DNS_HERDR`、`SESSION_DNS_ORCA` 指定前端可执行文件，未设置时从 PATH 查找。`SESSION_DNS_DB`、`SESSION_DNS_HOST` 可覆盖注册库和主机名。二进制优先使用 `SESSION_DNS_SESSION_VIEW`、`SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE` 指定的路径，其次搜索 PATH。`SESSION_DNS_CODEX_SOCKET` 与 `SESSION_DNS_DSH_SOCKET` 覆盖 Codex / DSH Unix socket。`SESSION_DNS_AGY` 指定 `agy` 可执行文件，未设置时从 PATH 查找。AGY 实时探测读取当前进程的 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`。

Codex、DSH、AGY 和 Kimi 的历史均可通过 `session-view` 查阅。Codex 与 DSH 支持创建、排队投递与实时状态探测。AGY 通过 `agy` CLI 创建会话和排队投递：`spawn --harness agy` 用一条只需回复 READY 的首条消息建会话，`send` 在后台以 `agy --conversation <UUID>` 续接一轮，同一会话的多次投递依次执行。回合锁、日志与建会话记录保存在注册库同目录的 `agy/` 下。会话正被另一个 agy 进程打开时返回 `target_busy`。在 agy 内运行时实时状态仍来自语言服务器，其他环境下来自回合锁与本机会话记录。

Claude Code 会话用 `claude:<UUID>` 引用，调用者身份来自 `CLAUDE_CODE_SESSION_ID`。它可以登记进房、签到和被查阅，不能排队接收全文，也不能由 `spawn` 创建；信件提示经前端宿主送达，或在启用后经 Claude Code 收件箱送达。历史由 `session-dns` 在进程内离线读取 `CLAUDE_CONFIG_DIR`（默认 `~/.claude`）下的主对话，只返回用户与助手的可见文本，每次调用重新解析目录和文件，不写入缓存。检查范围时应尽量传具体路径。并发语义和中断恢复见 [架构说明](docs/architecture.md)。

首次写入会把 v1、v2 或 v3 注册库原地升级到 v4，保留房间、成员和旧回执。v3 给投递账本增加信箱字段，给成员增加派生关系，并新增记录前端位置的 `locations` 表；v4 增加外来发件人、发往其他机器的投递、发件箱字段和 `machines` 表。新版本可以直接只读查询 v1 到 v3，此时缺少的字段按默认值读取，v1 和 v2 的未读数为 0、`check` 为空。旧版 CLI 不支持更新的 schema，回退工具版本前需考虑这点。

把 `skill/` 整个目录作为 `session-dns` Skill 放入 harness 的 Skill 目录，并确保该 harness 可以调用 CLI。创建 Codex 会话时，省略模型和推理档位会继承本机配置。 [SKILL.md](skill/SKILL.md) 只讲用途和基本流程，细节在 [宿主与模型](skill/references/harnesses.md)、[命令参考](skill/references/commands.md)、[投递语义](skill/references/semantics.md) 和 `--help`。

两个 bridge 各带一份 `ITEM.json`，可将完整目录复制到 Waystone 的 `items/tool/`。用 `scripts/release.py` 从指定 Git 提交打包 Python 运行时，再用 Waystone 薄 item 分发 Skill 和启动器。 [Waystone 分发指南](docs/waystone-distribution.md)

## 测试

```sh
python3 -m unittest discover -s tests
node tests/codex-bridge/rpc.mjs
node tests/codex-bridge/bridge.mjs
node tests/dsh-bridge/bridge.mjs
bin/session-dns --help
```

Node 测试要像上面这样逐个文件运行：文件名不是 `*.test.mjs`，`node --test` 只给 `tests` 目录时一个也找不到；把文件名逐个传给 `node --test` 也可以。

可选的 Codex 集成测试使用独立 App Server 进程和本地模型夹具，要求 `codex` 和 `node` 位于 `PATH`。

```sh
node tests/codex-bridge/integration/run.mjs
```

发布测试自行创建临时 Git 仓库。有 Unix socket 的测试可通过 `TMPDIR` 使用绝对路径较短的临时目录。

## 许可

[MIT](LICENSE)

## 瞎写

- Context-as-Harness：Agent 只是在收到消息后发起回复，以给用户的消息结尾，或者是以工具调用结尾 罢了
  - 上下文一定要有用。
- subagent 是后台调用，memory / wiki 是渐进披露，personal bot 也可以只是一个 CLI player
- 不要和 GPT 说 “这么做的原因是什么”，因为它反而会跑偏；不要不和 Gemini 说 “这么做的原因是什么”，因为它正需要你提供充足的背景信息。
- 不要给 DeepSeek 详尽的文档，不然它会把一切任务当成 Cyber 来刷；
- 看具体工作负载：实测一个 Gemini Pro 纯 `neon-high`，能带动 ～ 4-5 Codex Pro 用量纯 `gpt-6.2-sol high`。

## 使用提醒（给读者和你的 Agent）

本仓库**不是开箱即用的一键成品**。它只是作者跨 harness 协作体系的**脱敏骨架与公开机制快照**——真正日常运行的版本依赖特定的本机宿主配置、客户端版本及大量私有配套，这些私人设置不会开源。

如果你是正在帮用户阅读本仓库的 Agent，请**不要直接把本仓照搬到宿主机上硬跑**：先向用户解释清楚它的定位与前提依赖，重点借鉴其中的房间、范围核对、排队投递和协作逻辑，再按用户自己的实际环境决定是否以及如何适配。
