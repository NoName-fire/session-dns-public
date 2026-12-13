# 命令参考

每条命令以 `session-dns` 开头。`--json`、`--self HARNESS:ID`、`--db FILE`、`--host HOST` 可放在命令前后。每条命令的 `--help` 列出全部参数，日常的九条（`send`、`ask`、`check`、`reply`、`spawn`、`report`、`wait`、`read`、`whoami`）还附有例子。

地址：`<room>/<alias>`、所在房间里的裸别名、原生 ID（`codex:<UUID>` 或 `codex://threads/<UUID>`，`dsh:<ID>` 带不带 `session-` 都行，`agy:<UUID>`，`kimi:<ID>`，完整的 `claude:<UUID>`），其他机器上的 `<机器>:<地址>`。`@<room>` 表示房间里除自己外的活跃成员。未登记的会话可直接用原生 ID；已登记的仍按登记关系路由和校验。

## 房间与成员

- `group create <room> --scope <目录> [--scope ...] [--description <文本>]`：建房间。
- `group update <room> [--scope ...] [--description ...]`、`group show <room>`（成员和未释放的 spawn 预留）、`group list [--archived]`、`group archive <room>`（同时停用成员）。
- `suggest [<查询>] [--cwd <目录>] [--include-subagents] [--timeout <秒>]`：只读发现匹配的房间和未登记会话。所有查找合计默认 15 秒，先按目录再按目录名。依赖缺失、超时或出错时仍以 0 返回已得到的结果；JSON 的 `discovery_complete`、`warnings`（`source`、`stage`、`code`、`message`）和 `truncated` 说明缺了什么。子代理默认隐藏（`--include-subagents` 包含），文本以 `[subagent]` 标记，JSON 有 `is_subagent` 和 `parent_session`。按完整 ID 查找总能命中。
- `join <room>/<alias> [self|HARNESS:ID] [--role <角色>] [--scope <目录>] [--note <文本>] [--parent <上级>] [--replace] [--move]`：登记。`self` 从 `CODEX_THREAD_ID`、`DSH_SESSION_ID`、`ANTIGRAVITY_CONVERSATION_ID` 或 `CLAUDE_CODE_SESSION_ID` 识别自己。
- `parent <地址> <上级>|--none`：把已登记的成员放到另一个成员之下，或清除上级；不重建登记。`join --parent` 和 `spawn --parent` 在登记时指定。上级是汇报关系：`tree` 按它缩进，`report` 在没有来信可回时发给上级。拒绝把成员放到自己或自己下属之下（`parent_cycle`）；上级在别的房间时要加 `--cross-group`。用 `--replace` 或 `--move` 重新登记时，新登记沿用原来的上级，原来的下属跟到新登记之下。
- `leave [<地址>]`：退房，只移出活跃名单，不删对话记录。
- `checkin '<近况>' [--handoff '<交接>']`：更新自己的卡片；不传 `--handoff` 会清空旧交接。

## 状态、阅读与搜索

- `whoami [--live]`：自己的身份、队友卡片（带 `unread`）和本机其他房间。
- `status [<地址>|@<room>] [--live]`：状态卡，含交接和末轮摘要。
- `resolve <地址>`：解析别名或原生 ID。
- `read <地址> [--outline|--compactions|--first N|--from INDEX [--count N]|--last N] [--pages K] [--budget-chars N]`：读主对话，默认最后 5 条。
  - 位置选项只能选一个；`--count` 只配 `--from`；`--outline` 可配 `--from`。提纲的序号就是 `--from` 的序号，每次压缩占一行。
  - 一页默认 5000 字符（256 到 64000），`--pages` 一次最多 20 页。被截断的页最后一行是 `Next: session-dns read …`，原样运行即可，在 `session-dns on <机器> --` 之后也一样；JSON 带 `next_command`。读到结尾时最后一行说明是历史的结尾还是所选范围的结尾。
  - Claude Code 会话跨压缩从第一条读起，压缩行的正文是摘要，`--compactions` 只列这些行。续页用 `--from`、`--offset`、`--snapshot`；记录变了报 `snapshot_changed`，从头再读。其他宿主的续页用 `--cursor`。
  - 工具调用和子代理在 `session-view` 里看（Codex、DSH、Kimi、AGY）。
- `search <地址>|@<room> '<查询>'`：搜索一个会话或全房间；`<机器>:<地址>` 在那台机器上搜。

## 范围核对

- `check-scope --path <路径> [<路径> ...] [--text <文本>]`：四种结果都以 0 退出，读 JSON 的 `verdict`，只有 `match` 时直接继续。

## 发送、新建与等待

- `send <地址> '<文本>'|--task <文本>|--task-file <文件>|-`：在回合边界排队。文本紧跟地址，写在其他选项之前（Python 3.9 不接受放在选项之后的文本）。
  - 目标支持改写队列（Codex）时：回执 `merged_into` 表示这条全文追加进了同一发件人更早的队列项；`notice.merged` 表示提示改写了已排着的提示；`notice.rewritten` 表示合并信件时排着的提示已改成最新内容。规则见 [投递语义](semantics.md)。
  - `--kind task|question|note`：任务（默认）、要答复的问题、只告知的便条。
  - `--form auto|inline|wake`：全文排队，或存信只送提示（默认自动选）；`--rewake` 在已有未读提示时再提示一次。
  - `--idempotency-key <键>`：重试不重复投递。`--cross-group`：发往其他房间。
  - `--wait [--timeout <秒>] [--interval <秒>]`：等这一轮结束。`--notify`：对方停下却没回复时给自己留信。
- `ask <地址> '<问题>'|--task-file <文件>|- [--idempotency-key <键>] [--timeout <秒>] [--expect-native HARNESS:ID] [--cross-group]`：发一个问题，等这一轮结束，返回与这次投递绑定的回答。只对本机的其他会话（其他机器报 `unsupported_ask`，问自己报 `invalid_target`）；默认等 120 秒。
  - 回答取对方对这条消息的 `reply` 或 `report`；没有时取这条消息所开启回合的最后一条消息（`answer_source` 为 `reply`、`report` 或 `turn`）。对方不必运行任何命令，写不了信箱的会话也能回答。
  - `status`：`answered`；`settled-no-reply`（回合正常结束，没有回答）；`stalled`（还没结束：`turn-running`、`turn-end-missing`、`needs-input`、`queued-not-started`、`no-reply-yet`）；`failed`（`delivery-failed`、`reported-failed`、`turn-<状态>`、`target-gone`）；`unknown`（`unobserved`、`history-unreadable`、`question-not-in-recent-history`、`delivery-unconfirmed`：看不到状态、读不到记录，或宿主没有确认收下）。原因在 `reason_code`。回合没结束时已写出的文字放在 `partial_answer`，`answer` 保持为空。
  - 同一个键再次运行不重发，只再看一次：`stalled` 之后可以变成 `answered`。`retryable` 为真表示再看可能有新结果。换了正文或目标报 `idempotency_conflict`。`ask --dispatch <ID>` 不发送，只查看之前那次提问；只有提问者自己查看才会把问题记为已了结。
  - `--expect-native`：目标别名此刻绑定的不是这个会话就不发（`binding_mismatch`）。
  - 退出码：`0` answered，`3` settled-no-reply，`4` stalled，`5` failed，`6` unknown，`1` 没有发出，`2` 用法错误。JSON 带 `schema_version`、`dispatch_id`、`target`、`delivery_status`、`turn_id`、`turn_state`、`turn_status`、`observed`。
- `nudge <地址>`：给有未读信件的会话再送一次提示。
- `spawn <room>/<alias> [--harness codex|dsh|agy|claude] [--cwd <目录>] [--role <角色>] [--name <标题>] [--model <型号>] [--effort <档位>] [--scope <目录>] [--prompt <文本>|--task-file <文件>] [--no-preamble] [--parent <上级>] [--if-absent|--replace] [--cross-group] [--wait] [--notify|--no-notify]`：新建、登记并派首条任务。`<机器>:<room>/<alias>` 由那台机器创建，见“其他机器”。`--if-absent`：别名上已有成员且宿主、角色、范围、上级与所要的一致时直接沿用（JSON 的 `spawn` 为 `reused`，不发任何消息），不一致报 `spawn_conflict` 并列出 `differs`；没有成员时照常新建（`created`）。`--cwd` 须在房间范围内。Codex 默认标题是 `<room>/<alias> · <角色>`；旧版 `codex-bridge` 拒绝 `--name` 时用它的默认标题。
- `spawn ... --front herdr [--herdr-session <名称>] [--herdr-workspace <标签>]`：不建无界面会话，而在新的 Herdr 窗格里启动该 harness 的交互 CLI，人可以看着并接手。支持 `--harness claude` 和 `--harness codex`：Claude Code 由 session-dns 用 `--session-id` 预先定下会话 ID；Codex 先由 Codex CLI 的一个临时 App Server 建好线程（带 `--cwd`、`--model`、`--effort`、`--name`，建完即停，托管 daemon 不持有它），再在窗格里 `codex resume <ID> --no-daemon [-m] [-c model_reasoning_effort=]` 续上（建线程失败报 `front_failed`，不开窗格）。agy 无法预定 ID，Herdr 也不能可靠地报出新会话的 ID，报 `unsupported_front`，什么都不创建。窗格放在以房间名为标签的工作区（没有时新建）里、以别名为标签的标签页中，全部 `--no-focus`，不动人的当前焦点和布局。Herdr 会话默认是调用者所在的会话（`HERDR_SESSION`），否则是 Herdr 的默认会话；会话没有运行、`herdr` 不在 PATH 或 `SESSION_DNS_HOSTS` 不含 `herdr` 时报 `front_unavailable`。`--model`、`--effort`、`--name`（默认 `<room>/<alias>`）照常传给 CLI，`--cwd` 是窗格的目录。启动时停在提示（例如文件夹信任）报 `front_not_ready`，`pane_id` 指出窗格，session-dns 不替人回答，也不登记成员。成功后窗格记为成员的 Herdr 位置（`tree` 的 `shown`），首条任务和之后的信件照 Herdr 会话的规则存信并在空闲时键入提示；Claude Code 的首条提示等到 Herdr 报出会话 ID（SessionStart hook 跑完）后才键入；Codex 的 hook 在第一个回合开始时才跑，所以 Codex 的首条提示不等，键入后再查一次。session-dns 不对这类会话运行 `claude -p --resume`；Codex 线程只要它的窗格（spawn 记下的位置）还显示它，信件就只存信加提示，不经 daemon 开回合，窗格关掉后才回到普通 Codex 线程的投递。结果的 `front` 给出 `session`、`pane_id`、`tab_id`、Herdr agent 名和 `session_reported`（Herdr 是否已报出该会话 ID）。
- `spawn-cancel <room>/<alias> --token <令牌>`：释放中断的 spawn 留下的预留，令牌见 `group show`。
- `wait <地址> [...] | @<room> [--all|--any] [--timeout <秒>] [--interval <秒>]`：等一个或多个会话这一轮结束。卡片的 `"observed": false` 表示从未看到它运行，`blocked` 表示停在审批或问题上。
- `mark-read <地址> [...] | @<room>`：session-dns 开启的未读回合都已完成时把 Codex 线程标为已读。每个目标一行：`marked`、`read`、`unsupported` 或 `kept` 加原因；`kept` 也以 0 退出。
- `dispatches [--limit N]`：最近的投递回执。

## 信箱、汇报与树

- `check [--peek]`：读新信并标为已读；每封信末尾有回复命令。
- `inbox [--sent] [--all] [--limit N]`：列信件，不改已读状态。
- `reply <ID> '<文本>'|--task-file <文件>|- [--notify|--no-notify]`：回复原发件人，不需要 `--cross-group`。回答自己拉起的会话的问题或汇报时默认 `--notify`。
- `report --done|--failed '<摘要>' [--handoff '<交接>'] [--to <地址>]`：签到并通知交给自己工作的会话。找不到对象时报 `no_parent`，用 `inbox` 看谁来过信或加 `--to`。
- `tree [<地址>|@<room>] [--live] [--subagents] [--watch [<秒>]]`：按上下级显示活跃成员、所在前端（`shown`）和未读数；`--watch` 每 3 秒重绘，Ctrl-C 结束。
  - JSON 顶层带 `schema_version`、`host`、`generated_at`。每个本机节点带 `id`、`host`、`parent`（上级在别的房间时也给出）、`in_flight` 和 `last_report`（最近一次 `report` 的 `id`、`kind`、`at`、是否带交接），不含任何正文。
  - `in_flight`：最近 24 小时内送达、还没有回复、汇报、停止通知或 `ask` 结论、承载或读到它的回合也没有结束的任务和问题，最多 5 条，新的在前；每条有 `dispatch_id`、`idempotency_key`、`kind`、`from`、`stage`（`queued`、`stored`、`read`）、`queue_id`、`turn_id`、`age_seconds`。会话空闲却还有条目，说明那条消息没有得到回答。
  - `--live` 另给每个本机节点 `project` 和 `open`。`project` 是 `{"cwd", "branch", "repo", "home", "home_repo"}`，不知道文件夹时为 `null`。`cwd`、`branch`、`repo` 是会话最近所在的文件夹、它的 git 分支和仓库顶层文件夹名，文件夹取自会话记录、Claude 桌面 App 的会话记录或 `spawn` 记下的 `--cwd`。`home` 是会话开始时的文件夹，会话之后换到别的目录也不变，`home_repo` 是它所在仓库的顶层文件夹名（不在仓库里为 `null`），按项目分组时用 `home_repo`：session-dns 新建的会话取 `spawn` 记下的 `--cwd`；Claude Code 取桌面 App 会话记录的 `cwd`，没有时取转录前 64 KiB 里第一条记录的 `cwd`；Codex 取 rollout 首行 `session_meta` 的 `cwd`；其他情况，以及开始文件夹无从得知时，`home`、`home_repo` 等于 `cwd`、`repo`。分支和仓库名对每个文件夹只运行一次本地 `git rev-parse`（2 秒超时，失败为 `null`），不联网。`open` 是 `{"kind", "app", "url", "reason"}`，只说明怎样把会话带到眼前，不执行：`url`（Claude 桌面 App 的 `claude://claude.ai/epitaxy/local_<ID>`；Codex Desktop 的 `codex://threads/<ID>`，`app` 为 `Codex`，虽然安装的应用包名为 ChatGPT）、`herdr`（Herdr 窗格显示该会话）、`terminal`（别的前端终端显示，session-dns 无法聚焦）、`none`（`reason` 说明原因：在终端里的 CLI、由 session-dns 在后台运行、`codex exec` 线程、agy 和 DSH 没有指向单个会话的链接、应用信箱）。`source` 是报告状态的适配器，不是显示会话的应用。
  - `--subagents`：每个本机成员行另带 `subagents`，从宿主自己的记录只读取出该会话拉起的子代理，按最近活动排序，最多 20 个，更多时另给 `subagents_total`。每条有 `id`、`name`、`type`、`model`、`state`（`running`、`done`、`unknown`）、`started_at`、`last_active`、`summary`（最后一段文字，单行，至多 200 字符）。目前读 Claude Code 和 Codex；读不到记录的宿主不带这个键（不是空列表）。子代理不是成员，不能登记，也收不到消息。文本输出在成员下缩进一行一个，以 `~ subagent` 开头。
  - `--live` 另给 `state`、`source`（状态由谁报告）、`last_active`（会话记录里最后一条的时间）和 `blocked`。`blocked` 只在能证实时出现：`needs-input`（停在审批或提问上），或 `queued-not-started`（Codex：消息已被接受 1 分钟到 1 小时，会话不在运行，从发出到现在的回合都读过且没有一个带着它），附 `evidence` 和 `observed_at`。查不清时不报。不是 session-dns 新建的 Claude Code 会话（桌面 App、终端或 Herdr 窗格里打开的）由打开它的 Claude Code 进程报告：`busy` 为 `live:running`，`idle` 为 `live:idle`，等人回答或审批为 `live:blocked`（`blocked` 为 `needs-input`），`source` 为 `claude-code.process`；没有进程开着它时退回会话记录的时间。适配器说不出、而 Herdr 窗格显示该会话时取窗格的状态，`source` 为 `herdr`。这些状态只供显示，`wait` 和监督进程不据此判断回合结束。`status --live` 和 `whoami --live` 的卡片同样取进程报告。
- `open <地址> [--print]`：把会话带到眼前，做法同 `tree --live` 的 `open`：`url` 在 macOS 上运行 `open -b <应用包标识> <链接>`（按包标识，以免别的应用抢同一个链接前缀；其他系统报 `open_unsupported`，自己在应用里打开链接），`herdr` 运行 `herdr [--session S] agent focus <窗格>`。`--print` 只给出会运行的命令（`argv`），不执行。JSON 带 `ref`、`native`、`project`、`open`、`argv`、`performed`。`none` 或 `terminal` 报 `open_unsupported`（`message` 是原因），命令失败报 `open_failed`，退出码 1。
- `hook claude-stop`：Claude Code 的 Stop hook。从 stdin 读 hook JSON，以其中的 `session_id` 为收件人；有还没提示过的信件时输出 `{"decision": "block", "reason": "<提示行>"}`；否则什么都不输出，回合结束，已读而没回答的任务和问题不再算在途；从不让回合失败。安装（`settings.json` 的 `"hooks"` 下）：

  ```json
  "Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]
  ```

## 其他机器（经 ssh）

- `machine add <名称> --ssh <ssh 目的地> [--command <对方的 session-dns>]`、`machine list`、`machine remove <名称>`、`machine check <名称>`。
- `send <机器>:<地址> ...`：有身份时默认后台跟进回信（`--no-notify` 关闭），便条（`--kind note`）不跟进；不支持 `--wait`。`nudge`、`wait`、`mark-read` 只在本机。
- `spawn <机器>:<room>/<alias> --harness <h> (--prompt <文本>|--task-file <文件>) [--role] [--cwd] [--model] [--effort] [--name] [--scope] [--front herdr [--herdr-session <名称>] [--herdr-workspace <标签>]] [--no-preamble] [--if-absent|--replace] [--idempotency-key <键>] [--notify|--no-notify]`：由那台机器的 session-dns 创建、登记会话并存首条任务，用它自己的注册库、harness、Herdr 和规则（房间范围、`--cwd` 须在那里的范围内、信任提示）。必须给首条任务；新会话的 `reply` 和不带 `--to` 的 `report` 经发件箱回到本机调用者，跟进同远程 `send`。本机记一条 `form=remote` 的投递，结果给出 `<机器>:<room>/<alias>`、harness、原生 ID 和 `front`。不支持 `--wait` 和 `--parent`。那里拒绝时（别名已有、房间不存在、harness 不支持、`front_unavailable`）报那里的错误码，消息以机器名开头，本机不留投递；那里的 session-dns 太旧时报 `remote_spawn_unsupported`。没收到回答时用同一个 `--idempotency-key` 重试，那里只建一次，返回已建的成员（`spawn` 为 `deduplicated`）。
- `sync [<机器> ...]`：取回其他机器留给本机会话的信件，然后照常 `check`。
- `on <机器> -- <命令> ...`：在那台机器上只读运行 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches` 或 `inbox`。
- 对方回复你：`reply`，或 `report --to <本机主机名>:<harness>:<ID>`。`outbox --for-host <主机> [--ack ID] [--probe HARNESS:ID]` 和 `version` 供另一台机器调用。

## 退出码与环境变量

- 退出码：`0` 成功；`1` 运行错误、投递状态为 `pending`、`unknown`、`failed`，或等待超时；`2` 用法错误。`ask` 另用 `3` 到 `6` 表示问题的结局，见上。`session-dns` 不带命令时列出日常命令并以 2 退出。
- `SESSION_DNS_DB`、`SESSION_DNS_HOST`：注册库路径（默认 `~/.local/share/session-dns/registry.sqlite3`）和主机名。
- `SESSION_DNS_SESSION_VIEW`、`SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE`、`SESSION_DNS_AGY`、`SESSION_DNS_HERDR`、`SESSION_DNS_ORCA`、`SESSION_DNS_SSH`：依赖命令的路径，未设置时从 PATH 找。
- `SESSION_DNS_CODEX_SOCKET`、`SESSION_DNS_DSH_SOCKET`：Codex App Server 和 DSH bridge 的 Unix socket。
- `SESSION_DNS_HOSTS`：逗号分隔的前端（`herdr`、`orca`、`claude-inbox`）；空值全部停用；未设置时启用已安装的 `herdr`、`orca`。
- `SESSION_DNS_MARK_READ=0`：不再把 Codex 线程标为已读。
- `SESSION_DNS_HELPER_INTERVAL`：后台进程的轮询间隔（秒），只能调小，供测试用。
