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

- **Codex** 使用支持排队 RPC 的本机 App Server。默认 socket 是 `$CODEX_HOME/app-server-control/app-server-control.sock`，未设 `CODEX_HOME` 时目录是 `~/.codex`。使用默认 socket 时，`session-dns` 不向 bridge 传 `--socket`，bridge 在连接失败后会尝试从 `PATH` 调用 `codex` 启动受管 daemon，也可以先运行 `codex app-server daemon start`。受管 daemon 使用自己固定的 Codex 包，CLI 升级后它可能比 CLI 旧。bridge 调用失败且 daemon 版本低于 CLI 时，`session-dns` 在没有回合运行的前提下执行 `codex app-server daemon update --from-cli --yes` 并重试一次；不能自动修复时，错误信息给出原因和手动命令。设置了 `SESSION_DNS_CODEX_SOCKET` 时沿用所选 socket，需要自行确保它已在监听，也不做上述更新。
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

一次性联系未登记的本机会话，可用 `session-dns send "codex:$thread_id" --task '请汇总审阅结果'` 或 `session-dns send "dsh:$session_id" --task-file task.md`。也接受 `codex://threads/<UUID>` 和 `agy:<UUID>`。若 ID 已登记到房间，仍按登记关系校验跨组发送。

## 信箱、派生关系与完工通知

每条消息都写入注册库，归属于发送时解析出的原生身份 `(host, harness, native_id)`。收件人按 `whoami` 的方式识别自己，因此改别名、换房间不影响信箱，被 `--replace` 顶替的旧别名也不会把信件交给新会话。

- **两种投递形式**：`inline` 沿用原有做法，把全文排进目标队列。`wake` 先把正文存进信箱，只向目标投递一行提示：``[session-dns] N new message(s) from SENDER. Run `session-dns check` to read and handle them.``。提示依次尝试目标 harness 的原生队列和能定位该会话的宿主（见下节）；都没有时状态为 `stored`，等收件人自己运行 `check`。
- **自动选择**：`send` 默认 `--form auto`。目标支持排队、正文不超过 4000 个字符且没有未读的 `wake` 信件时用 `inline`，否则用 `wake`。不能排队的目标（如 Claude Code）只要有宿主能定位，`task` 也能经宿主送达；既不能排队也没有宿主可以唤醒时，`task` 仍报 `unsupported_send`，可显式加 `--form wake` 留信；`question` 和系统生成的回复、汇报直接留信。
- **安静的便条**：`--kind note` 从不提示、从不开启回合，总是存为 `form=wake`、`stored`，计入 `unread`，收件人下次 `check` 时读到。不需要对方处理的近况用 `note`，需要回答或处理的用 `question` 或 `task`。
- **合并提示**：目标已有提示送达但仍未读的信件时，新的 `wake` 信件只入库不再提示，加 `--rewake` 强制再提示一次。`nudge REF` 为有未读信件的目标补发提示。
- **收信与回复**：`check` 返回调用者未读的 `wake` 信件并标为已读，`--peek` 只看不标。每条信件附带回复命令。`reply ID TEXT` 把回复发给原发件人，不需要 `--cross-group`。`inbox` 列出收件或 `--sent` 发件，不改变已读状态。
- **派生关系**：`spawn` 记录由哪个成员拉起，`tree` 按这一关系显示活动成员的树。
- **完工通知**：子会话用 `report --done '<摘要>'` 或 `--failed` 签到并通知拉起它的会话。`spawn` 在调用者有身份时默认 `--notify`，`send --notify` 需显式开启：命令返回后由一个脱离终端的监督进程等待目标停下，若目标没有用 `report` 汇报，就给发件人留一封 `settled` 信件，写明谁停了、观察到的状态和最后一条可见消息。`--wait` 已等到目标停下时不再启动监督进程。监督进程的日志在注册库同目录的 `watch/` 下。

session-dns 仍只在回合边界排队，不打断正在运行的回合。

## 前端宿主：Herdr 与 Orca

有些会话没有原生队列，但显示在终端前端里。session-dns 内置两个宿主，命令找到对应可执行文件时默认启用：

- **Herdr**（`herdr`，或 `SESSION_DNS_HERDR` 指定的路径）：在所有运行中的 Herdr 会话里按 agent 会话 ID 找到对应窗格。agent 空闲时用 `herdr agent prompt` 键入一行提示；agent 正在工作、状态未知或停在确认对话框时不键入。每次命令后还会给窗格写上 `dns`、`unread`、`parent` 元数据。
- **Orca**（`orca`，或 `SESSION_DNS_ORCA`）：Orca CLI 无法按会话 ID 查找终端，只能使用会话自己记录的 `ORCA_TERMINAL_HANDLE`。先等终端空闲最多 3 秒，再发送提示并等待提交；Orca 只确认收到输入时结果为 `unknown`，session-dns 不会自行重发。

提示只在 agent 空闲时键入终端。所有能定位目标的宿主都回答忙时，信件保持 `stored`，并为该目标启动一个后台唤醒进程：每隔几秒重试，送达一次提示后退出；目标已没有待提示的未读信件或等满 6 小时也会退出。同一目标只有一个唤醒进程，日志在注册库同目录的 `watch/` 下。

带调用者身份运行的命令会尽力记录前端注入的位置变量：Herdr 的 `HERDR_PANE_ID`、`HERDR_WORKSPACE_ID`、`HERDR_TAB_ID` 和 `HERDR_SESSION`，Orca 的 `ORCA_TERMINAL_HANDLE`、`ORCA_PANE_KEY` 和 `ORCA_WORKTREE_ID`。只读命令和显式 `--self` 不记录。Herdr 记录的窗格只作线索，仍须与实时快照中的 agent 吻合。

`SESSION_DNS_HOSTS` 控制启用哪些宿主：未设置时为所有已安装的前端，空值停用，`herdr`、`orca` 或 `herdr,orca` 按顺序选择。

`tree` 的每个节点显示 `shown`（前端名加窗格或终端）和未读数，末行提示用 `session-dns read <ref> --last N` 打开某个节点的历史。`tree --watch [SECONDS]`（默认 3 秒）原地重绘直到按 Ctrl-C，不经过分页器，可在普通终端或弹出窗格中使用，也可与 `--live` 合用。

## 命令速查

| 操作 | 用法 |
| --- | --- |
| 房间 | `group create NAME --scope DIR`、`group update NAME --scope DIR`、`group show NAME`、`group list [--archived]`、`group archive NAME` |
| 发现与登记 | `suggest [QUERY] [--cwd DIR] [--include-subagents] [--timeout SECONDS]`、`join GROUP/ALIAS [self\|HARNESS:ID] [--scope DIR] [--replace] [--move]`、`leave [REF]` |
| 身份与状态 | `whoami [--live]`、`status [REF\|@GROUP] [--live]`、`checkin NOTE [--handoff TEXT]` |
| 核对范围 | `check-scope --path PATH [PATH ...]`、`check-scope --text TEXT`，两种输入可合用 |
| 查阅 | `resolve REF`、`read REF --last N`、`search REF QUERY`、`search @GROUP QUERY`。Claude Code 的截断页按结果给出的命令用 `--offset`、`--budget-chars`、`--snapshot` 续读 |
| 创建 | `spawn GROUP/ALIAS [--harness codex\|dsh\|agy] [--name TITLE] [--cwd DIR] [--model MODEL] [--effort LEVEL] [--prompt TEXT\|--task-file FILE]` |
| 投递 | `send REF TEXT`、`send REF --task TEXT`、`send REF -` 从 stdin 读、`send REF --task-file FILE`。可加 `--idempotency-key KEY`、`--cross-group`、`--wait`、`--form auto\|inline\|wake`、`--kind task\|note\|question`、`--rewake`、`--notify`；`nudge REF` 补发提示 |
| 信箱 | `check [--peek]`、`inbox [--sent] [--all] [--limit N]`、`reply ID TEXT\|--task-file FILE\|-` |
| 派生与汇报 | `tree [REF\|@GROUP] [--live] [--watch [SECONDS]]`、`report --done\|--failed SUMMARY [--handoff TEXT] [--to REF]`、`spawn ... [--notify\|--no-notify]` |
| 等待 | `wait REF [REF ...] [--all\|--any]`、`wait @GROUP`。支持原生 ID |
| 对账 | `dispatches`、`group show NAME`、`spawn-cancel GROUP/ALIAS --token TOKEN` |

`--json`、`--self`、`--db`、`--host` 可放在命令前后。范围判定成功时四种 verdict 的退出码都是 0，自动化应检查 JSON 的 `verdict`，仅在 `match` 时继续。操作失败返回 1，参数错误返回 2。

`suggest` 的会话发现默认共用 15 秒。即使某次查找失败，仍以退出码 0 返回匹配的房间和已获得的候选。脚本可通过 `discovery_complete`、`warnings` 与 `truncated` 区分完整结果、失败步骤和截断页。

`suggest` 沿用 `session-view find` 的默认发现规则。支持子代理过滤的版本默认在宽泛查找中隐藏已识别的子代理。要同时发现子代理，加 `--include-subagents`。按完整 ID 查找仍可以命中未登记的子代理。

## 配置、Skill 与分发

默认数据库为 `~/.local/share/session-dns/registry.sqlite3`。`SESSION_DNS_HOSTS` 用逗号分隔启用的宿主（`herdr`、`orca`），空值表示停用，未设置时启用已安装的前端；`SESSION_DNS_HERDR`、`SESSION_DNS_ORCA` 指定前端可执行文件，未设置时从 PATH 查找。`SESSION_DNS_DB`、`SESSION_DNS_HOST` 可覆盖注册库和主机名。二进制优先使用 `SESSION_DNS_SESSION_VIEW`、`SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE` 指定的路径，其次搜索 PATH。`SESSION_DNS_CODEX_SOCKET` 与 `SESSION_DNS_DSH_SOCKET` 覆盖 Codex / DSH Unix socket。`SESSION_DNS_AGY` 指定 `agy` 可执行文件，未设置时从 PATH 查找。AGY 实时探测读取当前进程的 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`。

Codex、DSH、AGY 和 Kimi 的历史均可通过 `session-view` 查阅。Codex 与 DSH 支持创建、排队投递与实时状态探测。AGY 通过 `agy` CLI 创建会话和排队投递：`spawn --harness agy` 用一条只需回复 READY 的首条消息建会话，`send` 在后台以 `agy --conversation <UUID>` 续接一轮，同一会话的多次投递依次执行。回合锁、日志与建会话记录保存在注册库同目录的 `agy/` 下。会话正被另一个 agy 进程打开时返回 `target_busy`。在 agy 内运行时实时状态仍来自语言服务器，其他环境下来自回合锁与本机会话记录。

Claude Code 会话用 `claude:<UUID>` 引用，调用者身份来自 `CLAUDE_CODE_SESSION_ID`。它可以登记进房、签到和被查阅，不能接收投递，也不能由 `spawn` 创建。历史由 `session-dns` 在进程内离线读取 `CLAUDE_CONFIG_DIR`（默认 `~/.claude`）下的主对话，只返回用户与助手的可见文本，每次调用重新解析目录和文件，不写入缓存。检查范围时应尽量传具体路径。并发语义和中断恢复见 [架构说明](docs/architecture.md)。

首次写入会把 v1 或 v2 注册库原地升级到 v3，保留房间、成员和旧回执。v3 给投递账本增加信箱字段，给成员增加派生关系，并新增记录前端位置的 `locations` 表。新版本可以直接只读查询 v1 和 v2，此时未读数为 0，`check` 为空。旧版 CLI 不支持更新的 schema，回退工具版本前需考虑这点。

把 `skill/` 整个目录作为 `session-dns` Skill 放入 harness 的 Skill 目录，并确保该 harness 可以调用 CLI。创建 Codex 会话时，省略模型和推理档位会继承本机配置。 [SKILL.md](skill/SKILL.md) · [投递与等待语义](skill/references/semantics.md)

两个 bridge 各带一份 `ITEM.json`，可将完整目录复制到 Waystone 的 `items/tool/`。用 `scripts/release.py` 从指定 Git 提交打包 Python 运行时，再用 Waystone 薄 item 分发 Skill 和启动器。 [Waystone 分发指南](docs/waystone-distribution.md)

## 测试

```sh
python3 -m unittest discover -s tests
node tests/codex-bridge/rpc.mjs
node tests/codex-bridge/bridge.mjs
node tests/dsh-bridge/bridge.mjs
bin/session-dns --help
```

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
