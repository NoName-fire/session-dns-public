# 状态、作用域与投递语义

## 1. 状态级别

- 不加 `--live`：只看 transcript 时间戳。24 小时内有活动为 `recent`，否则或读不到为 `unknown`。
- 加 `--live`：按宿主探测控制面。探测失败时退回 transcript 证据，并保留失败原因。
- Codex：经 App Server 只读调用 `thread/loaded/list` 和 `thread/read`，不恢复线程。状态为 `live:running`、`live:blocked`（活动回合带 `activeFlags`，如等待审批或回答）、`live:idle`、`live:loaded`（已加载、状态未知）或 `offline`（`notLoaded`）。未加载的线程再读它的队列和最新一个回合：队列里有消息在等，或最新回合还没有结束时间（由占着线程的另一个进程在运行，例如 Codex 桌面应用），状态为 `live:running`，所以 `wait` 和回合后的已读标记对这类线程同样有效。
- AGY：session-dns 投递的回合在运行时为 `live:running`。否则有 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN` 时问本机语言服务器，没有时本机有会话记录为 `live:idle`，否则为 `offline`，此时看不到用户在 agy 里手动开启的回合。
- DSH：经 `dsh-bridge status` 读运行中的宿主，得到 `live:running`、`live:idle` 或 `offline`。
- Claude Code：session-dns 新建的会话有 session-dns 回合在运行（或排队）时为 `live:running`，否则为 `live:idle`（正被另一个 Claude Code 进程打开时原因里写明）。其他 Claude Code 会话没有 live 状态。
- Kimi：没有 live 状态。
- `checkin` 写下的近况和交接与探测无关，不需要后台模型。

## 2. 身份、别名与作用域

- 一个原生会话同时最多属于一个活跃房间。迁移用 `--move`，顶替别名用 `--replace`。
- 裸别名（如 `backend`）只在调用者所在的房间里解析，找不到时报错并列出候选，不跨房间猜。
- `check-scope` 的结果：
  - `match`：都在当前成员的范围内，也不与更具体或同级的其他房间冲突。
  - `outside_scope_known_group`：命中其他房间，返回 `conflicts` 和那里的成员。先问用户。
  - `outside_scope_unknown`：超出范围，也不属于任何房间。
  - `unregistered_self`：调用者不在任何房间，仍返回命中的房间。
- `--path` 比 `--text` 可靠，涉及具体文件时传路径。

## 3. 投递、幂等与恢复

### 投递

- session-dns 启动的宿主进程（新会话、之后的回合、codex-bridge、dsh-bridge、临时 App Server）不继承调用者的会话身份：环境里去掉各宿主的身份变量（`CODEX_THREAD_ID`、`DSH_SESSION_ID`、`ANTIGRAVITY_CONVERSATION_ID`、`CLAUDE_CODE_SESSION_ID`）、`CLAUDE_CODE_*` 和 `CLAUDE_AGENT_SDK_*`，以及前端位置变量（Herdr、Orca）。新会话只看到它自己的宿主给它的身份，`whoami` 不会因此报 `ambiguous_self`。
- session-dns 只在回合边界排队，从不打断正在运行的回合。Codex 走 `thread/queue/add`，DSH 走宿主的排队提示，AGY 在后台依次运行 `agy --conversation`，session-dns 新建的 Claude Code 会话在后台依次运行 `claude -p --resume`。
- 已入组的调用者发往其他房间需要 `--cross-group`。原生 ID 若已登记，按登记关系校验。
- 每条消息连同正文、类型和发件人写入账本，归属发送时解析出的原生身份。改别名、换房间不影响信箱，`--replace` 之后新会话读不到旧会话的信。
- `inline` 把全文排进队列，`check` 不返回它。`wake` 存下正文，只送一行提示，正文由 `check` 读取。
- `--form auto`：目标能排队、正文不超过 4000 字符、没有未读 `wake` 信件时用 `inline`，否则用 `wake`。
- 提示依次试原生队列和能定位该会话的前端。都没有时为 `stored`，等对方 `check`。
- 原生队列拒绝提示时（例如另一个客户端占着 Codex 线程），改由显示该会话的前端键入。都不显示时信件为 `stored`，回执的 `notice.refused` 和 `error` 保留拒绝原因，并启动唤醒进程。
- `inline` 全文被拒绝且有前端显示该会话时，改存为 `wake` 并经前端提示；没有前端时照旧报错。`reply`、`done`、`failed`、`settled` 被拒绝或结果不明时总是改存，回答不会丢。
- 提示送达后对方未读期间，新信件不再提示，除非 `--rewake`。`nudge` 按同样的路由补发。
- 队列项的编辑（目前只有 Codex，`thread/queue/list`、`update`、`delete`）是尽力而为：任何一步失败都退回普通投递，不会让命令失败，也不丢信。session-dns 只读写、删除自己在 `dispatches` 里登记过 `queue_id` 的队列项；用户在界面里键入的和其他发件人的队列项从不被读取、改写或删除。
- 提示行同一目标最多排一条：新提示发出前，若这个目标已有自己的提示还排在队列里，就改写其中最新的一条（回执 `queue_id`、`client_user_message_id` 沿用，`notice.merged` 为 `true`，`nudge` 结果里是 `merged`），其余仍在排队的旧提示删除。被合并的信件不再多一行。合并信件的提示也一样：`notice.rewritten` 说明排着的提示是否已改成最新的条数和发件人，提示已开始运行时为 `false`。
- 对方 `check` 之后没有未读信件时，自己排着的提示行被撤回（已经开始的不动）；这次 `check` 没有读到新信也会撤，之前读过信而留下的提示不会再单独跑一个回合。被撤回的提示对应记录里的 `queue_id` 和 `client_user_message_id` 清空，投递状态不变：这样 `mark-read`、`ask` 和 `tree --live` 不会去等一个永远不会开始的回合，也不会把它报成 `queued-not-started`。
- 提示在回合开始前读完信，就不该再开一个回合；同一目标也最多只有一条提示在等。三个层级，由适配器能力决定：可编辑队列（`supports_queue_edit`，Codex 和 DSH）是上面的改写和撤回；延迟提示（`supports_late_notice`，agy 和 session-dns 新建的 Claude Code 会话）由适配器自己持有提示，回合真正能开始时才向 session-dns 要提示文字，信已读完则不开回合，已有一条在等时新的并入它（回执 `notice.late`、`merged`），`wake_count` 在文字生成时才计一次，向 session-dns 询问失败时照常发出原来的文字；两者都没有的适配器照常发送。DSH 的队列项以请求 ID 作为 `queue_id`，只有已加载的桥接插件带有 `queue`、`queue-update`、`queue-delete` 三个动作（`health` 的 `actions` 列出）且会话有在线 agent 时才可编辑；插件较旧（宿主已加载旧版本，需要重新加载插件）、宿主离线或宿主报告队列为空值（未知，不等于空）时读不到队列，行为同改动之前，信被读完后可能留下一条过期提示。经前端键入的提示在每个前端键入之前再看一次信是否已读，宿主在自己的空闲等待之后也会再看（接受 `due` 回调的宿主），已读则什么也不键入，回执为 `stored` 并带 `notice.withdrawn`。原生队列拒绝后改走前端时，先改写或删除队列里自己排的提示，保证只剩一条。
- 同一发件人（同一 `from_harness`、`from_native_id` 和来源机器；没有身份的发件人从不合并）给同一目标连发 `inline` 全文时（`send`、`reply` 和 `report` 都算），若前一条还排在队列里，后一条（带自己的 `[session-dns]` 头）追加到那一队列项的文本后，中间隔一行 `[session-dns] Another message from the same sender follows. Handle each message, not only the last.`，免得对方只处理最后一条。新记录为 `queued`，`queue_id` 和 `client_user_message_id` 与前一条相同，回执带 `merged_into`（最先建立该队列项的那条消息的 ID）。因此按 `client_user_message_id` 找回合、`mark-read` 和 `dispatches` 对两条都有效。不合并的情形：任何一方是问题（`--kind question`，包括 `ask`）、`--wait`、`--notify`、合并后超过 4000 字符、队列项已开始或已不在、改写失败、其他机器代发的消息；这些都照常单独排队。
- `note` 不提示、不开启回合，以 `wake`、`stored` 入库，计入 `unread`。唯一的例外是 spawn 和 `staff` 给没有任务的成员的首条便条（幂等键以 `spawn-` 或 `staff-first:` 开头）：它在账本里仍是便条（不是未结束的任务，没有人等它，汇报不绑定它，监督进程不跟它），但总会开启成员的第一轮：放得进队列时全文排队；超过 inline 上限、或会话只有前端能显示时，存信并像任务一样发一行提示。之后的提示、唤醒进程和 Claude Code 的 Stop hook 在它被读之前都把它算作该处理的信。普通便条仍从不提示。
- 结果为 `unknown` 的提示可能已送达，不会自动重发。
- 有身份的会话发出的 `inline` 任务开头有一行 `[session-dns] task <ID> from <发件人>`，写明回复和汇报的命令。`spawn` 的首条任务也一样，可以 `reply`；头行之后是前言（房间、身份、范围、队友和签到约定，有章程时再加章程全文），再是任务，`--no-preamble` 只去掉前言（连同章程）。记录的正文只有任务；首条任务改为存信时，正文带上前言。没有身份的调用者拉起的会话没有头行，前言里写明怎样 `report`。
- `check` 写入 `read_at`，`--peek` 不写。它末尾说明信件来自本机注册库（和登记过的机器），`reply` 写回同一个注册库。
- Claude Code 的 Stop hook 不拦下停止时，这个回合真的结束了：会话已读、还没关闭的任务和问题随之关闭，不再出现在 `tree` 的 `in_flight` 里，之后的回复照样有效。hook 拦下停止（还有没提示过的信件）时什么都不关，未读的信件也不关。

### 前端与唤醒

- Herdr 按会话 ID 找窗格，Orca 用会话记录的 `ORCA_TERMINAL_HANDLE`。只在 agent 空闲时键入。忙、状态不明或停在对话框时不键入。Herdr 报 `agent_prompt_stalled` 或 Orca 只确认收到输入时为 `unknown`。
- 所有前端都忙时信件为 `stored`，每个目标最多一个唤醒进程，每 5 秒重试，送达一次提示、没有待提示的信件或满 6 小时后退出。队列拒绝过时，它每分钟才再问一次队列。
- `claude-inbox` 默认关闭。启用后提示以一行 JSON 写入 `CLAUDE_CODE_MESSAGING_SOCKET`，`queued` 只表示已写入；session-dns 不改接收方的 `crossSessionInbound` 设置。
- 带身份的写命令记录前端注入的位置变量，`tree` 以 `shown` 显示。

### 其他机器

- 没有服务器：经系统 `ssh` 在对方运行 `session-dns`，多跳交给 ssh 配置。只有能开 ssh 的一方主动连接。
- 远程 `send` 先在本地记账，再在对方投递；同键重试两边都只投递一次。ssh 没运行命令为 `failed`，开始后超时为 `unknown`。
- 对方给本机的信件留在它的发件箱，由 `sync` 或跟进进程取回。对方推送时 ssh 失败，信件同样改存发件箱。
- 跟进进程每 15 秒拉取一次，最长 24 小时，连续 20 次失败后写 `unreachable`。目标无法观察时放慢到 60 秒、5 分钟，满 24 小时不写信就关闭。写 `settled` 前再拉取一次，已回复则不写。

### 等待与完工通知

- `wait`、`send --wait`、`spawn --wait` 和监督进程用同一条规则判断回合结束：
  - harness 报 `live:running` 是在工作；`live:idle`、`live:loaded` 在见过工作或启动宽限期过后算结束。
  - harness 报不出 live 状态时由显示该会话的前端判断：连续两次空闲且见过工作或已过 20 秒算结束；窗格消失为 `gone`，只在见过它之后才算。
  - `offline` 只在见过 live 之后算结束。从未见过 live 时 `wait` 仍返回，目标标为 `"observed": false`，它可能还在终端里工作。
  - `live:blocked` 或前端停在对话框时，`wait` 返回该目标，状态为 `blocked`。监督进程只提醒一次，继续观察。
- `wait @<room>` 跳过自己。超时退出码为 1。连续 3 次探测为 `unknown` 且没有前端时报 `wait_probe_failed`。
- `report` 写签到，并把 `done` 或 `failed` 发给谁，见下面「谁收到汇报」。
- `ask` 按同一条规则等回合结束，再判断回答：
  - 先看对方对这条消息的 `reply` 或 `report`；`report --failed` 记为 `failed`。
  - 否则在对方最近的记录里找带这条消息 ID 的那条用户消息，取它之后、下一条用户消息之前的最后一条助手消息。只有确认回合已结束才算 `answered`：Codex 的回合记录为 `completed`；或后面已有新的用户消息；或会话不在运行，且连续两次读到的记录相同。Codex 的回合记录还是进行中时，不管会话看起来是否空闲，都不算结束。
  - 回合没结束时那段文字只放在 `partial_answer`。Codex 的回合记录为失败或被打断、DSH 的回合以 `completed` 以外的方式结束（如 `aborted`）时，结果是 `failed` 加 `turn-<状态>`，已写出的文字不算回答。DSH 的这项检查由宿主里的 dsh-bridge 插件回答：会话没有加载在宿主里，或插件是旧版时查不到，按原来的方式只看记录。agy 和 Claude Code 报不出回合是否异常结束，只能看到“结束”。
  - agy 把收到的消息记在 `<USER_REQUEST>` 标签里，`ask` 按这个格式找问题；正文里引用的 `[session-dns]` 字样不算。
  - 会话空闲而记录里始终没有这条消息，结果是 `stalled` 加 `queued-not-started`：宿主接受了消息，但没有会话在消费它的队列。
  - 消息以存信方式送达（过长，或对方不支持排队）时只认 `reply`；对方读到这条信之前结束的回合与它无关，结果是 `stalled` 加 `no-reply-yet`。读到它的回合已经结束（Claude Code 的 Stop hook 关闭了它）而没有回复时，`ask --dispatch` 的结果是 `settled-no-reply`，之后的回复仍算 `answered`。
  - 宿主没有确认是否收下消息时结果是 `unknown` 加 `delivery-unconfirmed`，用同一个键再看；只有明确拒收才是 `failed`。
  - 别的进程（Desktop 或终端）持有 Codex 会话时，正在跑的回合在记录里显示为被打断且没有结束时间；一天之内的这种回合按进行中处理。
  - 启用 Desktop 队列时，没加载的 Codex 会话分两种：session-dns 自己建的会话由受管 daemon 重新加载并立刻开始回合，其余的只排进队列，等创建它的应用（Desktop）加载后消费。自己建的会话靠建会话时写入的 `threadSource: session-dns` 识别，早先建的按 originator（`waystone-codex-bridge` 或 `session-dns`）识别；daemon 给新会话记的 originator 是它启动后第一个连接的客户端名，所以不能只靠它。
  - 所以团队的 root 要是随时收得到信的会话：用 `spawn` 建的会话收得到。启用 Desktop 队列时，在 Codex Desktop 里建的对话只在应用加载着它时才收信，发给它的汇报和审计报告会一直等着；root 改用 `spawn` 建，再用 `parent @<room> <root>` 把团队移过去（见 [团队](teams.md)）。
  - `ask` 得出不会再变的结论后，这条消息不再出现在 `tree` 的 `in_flight` 里。
- 监督进程（其他机器上的目标由跟进进程）最长观察 24 小时。结束后若目标没有能到达发件人的汇报或回复，发件人收到一封 `settled` 信件，写明状态、观察位置、消息是否仍未读和末条可见消息。
- 无法观察时先等 15 分钟回复或汇报；期间 Stop hook 表明读到这封信的回合已结束时，立即发信说明对方读了信、回合结束而没有回复或汇报。都没有时只发一封信，说明不会再有停下通知。每条消息最多一封 `settled`（幂等键 `settled-<dispatch>`），停在审批时一封提醒（`blocked-<dispatch>`）。
- 监督进程在 `send --notify`、`spawn`（调用者有身份时默认）和 `reply --notify` 时启动；结果为 `unknown` 时也启动，`failed` 不启动。`--wait` 看到真正的结束时不启动。

### 谁收到汇报

按顺序取第一个成立的：

1. `--to <地址>`，或 `--to parent`。点名的收件人正是不带 `--to` 时会收到这份汇报的人（未结束任务的发件人；spawn 的首条任务则是上级）时，汇报绑定到这样最新的一项任务并结束它；否则不绑定任何任务，所有未结束的任务仍未结束。
2. 发给调用者的最新一条*未结束任务*的发件人。任务一直未结束，直到调用者对它汇报（绑定到它的 `report`）；只 `reply` 不算结束。spawn 自己的首条任务也算：有上级时，这份汇报发给上级（上级代表拉起它的会话），仍绑定到首条任务。
3. 最新一条还没回答的问题的发件人：调用者没回答、承载它的回合也没结束的问题。
4. 调用者的上级，上级已离开房间也一样。
5. 谁都没有（见下）。

所以任务不论新旧都先于问题，还没回答的问题仍先于上级。汇报绑定（`reply_to`）到它回答的任务或问题，那一条随之结束，下一份汇报发给列表里的下一项。

只算调用者真正收到的信：wake 信，以及宿主接受了的全文信。投递失败或未确认的信不算，本机为发往另一台机器的会话留的副本也不算（即使原生 ID 相同）。汇报中途失败（对方机器拒绝，或调用失败）不结束任务：重试发给同一收件人，绑定同一任务。

spawn 的首条任务靠幂等键识别：`spawn-` 加这次 spawn 的预留令牌。这种形式的键是保留的：`send`、`ask` 和来自别的机器的信若用以 `spawn-` 开头的幂等键，报 `reserved_key`。`staff` 重发首条消息时用 `staff-first:` 开头的键。

任务拿到了汇报而还有问题没回答时，结果用一行提醒（JSON：`unanswered: {"id", "from", "reply_command"}`）：

```
Question <id> from <room/alias> is still unanswered: session-dns reply <id> '...'
```

汇报发给了上级以外的会话、而调用者有上级时，上级另收到一行便条：`<room/alias> reported done to <收件人> (message <id>): <摘要首行>`。便条不开回合，上级在下次 `check` 时读到。便条送不到时汇报照样成功，结果带 `parent_copy.error`。

对团队的影响：秘书或同级发来的任务会把 worker 的汇报引到那个发件人那里，lead 通过便条知道。不该截走汇报的同级和秘书应发 `--kind note` 或 `--kind question`（或用 `ask`），不要发任务。

谁都收不到时（没有上级，也没有来自会话的任务或未回答的问题，例如从普通终端拉起的会话）汇报不失败：

- 签到卡片照常记下结果；
- 账本记一行，`form` 为 `record`、投递状态 `recorded`，发件人和收件人都是调用者，且已读。`tree` 把它显示为成员的 `last_report`，不再把它之前的工作列为在途；`dispatches` 列出它，调用者自己的 `inbox --sent` 也列出它（收件人是自己）；`inbox` 的收信一侧、`check` 和 `check --id` 从不返回它，也不能回复它；
- 命令以 0 退出，说明没有通知任何人以及怎样发出：`session-dns report --done '<摘要>' --to <地址>`。

JSON：`{"member": …, "dispatch": {…, "form": "record", "delivery_status": "recorded"}, "notified": null, "hint": "…"}`。

有身份但不在任何房间的调用者拉起的会话，汇报发给该调用者（它首条任务的发件人）。

### Codex 未读标记

- 只经 App Server 的 `thread/read`、`thread/turns/list` 和 `thread/readState/update` 操作，不写 Codex 的文件，不启动 daemon。
- 从最新回合往回检查到第一个未读回合。每个都须 `completed`，且第一条用户消息的 `clientId` 在账本里，或正文以 `[session-dns] ` 开头。否则 `kept` 并写明原因。
- 更新带上开头读到的 `revision`。期间线程有变化时 App Server 拒绝，结果为 `kept`，不重试。
- `wait` 和监督进程在正常结束（`idle`、`loaded`、见过 live 后的 `offline`）后调用，结果写在 `read` 字段。其余投递由每个目标一个的标记进程跟到结束再标，日志在 `watch/read-*.log`；标记后又有投递或线程又变为活动时它继续跟。

### 幂等与恢复

- 键、发件人、目标和正文相同且原回执为 `queued`、`completed`、`stored` 时，返回原回执并标 `deduplicated`。
- 同键但发件人、目标、正文或登记关系不同：`idempotency_conflict`。
- 原回执为 `pending`、`unknown`、`failed`：`dispatch_already_attempted`。先用 `dispatches` 和 `read` 核对，再换新键重发。
- 调用 bridge 之前先写 `pending` 回执。
- `spawn` 先写别名预留，再建线程，登记后释放预留，最后派首条任务。中途中断时预留留在 `group show` 里：核对线程后用 `spawn-cancel` 释放，再 `join` 认领或重新 `spawn`。
- `spawn` 建出会话却登记失败时报 `spawn_registration_failed`，能释放预留时释放，并给出认领该会话的确切命令（也在 `details.claim` 里），例如 `session-dns join room/worker codex:<ID> --role Worker --parent room/lead`（spawn 用了 `--model`、`--scope`、`--replace`、`--cross-group` 时一并带上；预留没能释放时先给一条 `session-dns spawn-cancel ROOM/ALIAS --token TOKEN`）。

### 投递进行中改成员关系

- `join`、`parent`、`leave`、`group archive` 和 `spawn` 的登记步骤独占注册库的路由锁；每次投递在和宿主交谈期间（最多约 15 秒）共享持有它。前者会等正在进行的投递，最多 `SESSION_DNS_ROUTING_WAIT` 秒（默认 30；`0` 恢复以前立即失败的做法），之后才报 `routing_busy`（"Timed out after N s waiting for active deliveries to finish. Retry the edit."）。

## 4. 证据包（digest）

`digest` 只读登记库、信件账本、签到历史（`checkins` 表；`checkin` 和 `report` 每次追加一条，此前没有命令读它）、各成员一次实时探测、宿主的子代理记录和本机 git。它从不写登记库：`tree --live` 发现某条信的回合已经结束时会把它关掉（`closed_at`），`digest` 只把它报成 `settled`，不写。没有模型调用；状态不变时，两次结果只有年龄和 `generated_at` 不同。

到达：`report` 的路由、`tree` 的 `in_flight` 和 `digest` 用同一个判断。信已存进收信人在本机的信箱（wake 信，不论提示是否送达，`check` 都读得到）、会话的宿主已把全文排进队列（inline 信 `queued`/`completed`）、信在本机发件箱里等另一台机器取（`outbox`），或另一台机器已经接收（`remote` 且对方给了回执），就算到达。对方拒收、或在存下之前发送就失败，不算到达；投递还在进行或无法确认（`pending`、`unknown`）也还不算。`report` 的记录（没人可告诉时，`form: record`）不送达任何人。

工作状态跟着 `report` 的路由走（每个任务或问题取第一个成立的）：
- 没有到达（`arrived: false`）：投递失败时为 `failed`（没有 `answer_id`，`reason` 写 `delivery failed: …`），否则为 `unconfirmed`；都不算未结束。若之后有对它的回答到达，说明它其实到了，按下面的规则算。存进信箱、只是提示没送到的信已经到达，`reason` 写 `notice failed: …`。
- `done` / `failed`：收信人绑定它（`reply_to`）的汇报已到达；有几份时以最后到达的那份为准（`answer_id` 指向它）。被拒收的汇报不结束任何工作，路由下一次仍把汇报绑定到这件任务上。一份汇报只结束它发出时绑定的那一件。
- `answered`：只用于问题，收信人的回复已到达。被拒收的回复不算。
- 任务收到已到达的回复不算结束：状态照旧，`replied: true`、`reply_id` 指向那封回复，任务仍未结束，仍列在 `waiting`。
- `settled`：同前（载着它的回合已结束，或监督进程已给出最后结论）。问题到这里就结束了；任务仍欠一份汇报，所以仍未结束。
- `read`：收信人用 `check` 读过（全文信），还没回答。
- `queued`：全文已排进会话的队列；账本不记录回合是否已经开始处理它。
- `delivered`：已在收信人信箱里（wake 信、存信）或已由另一台机器接收，还没读。
未结束（`open: true`）= `queued`、`delivered`、`read`，以及任务的 `settled`，而且有人能收到回答：有发信人，或者是 spawn 的首条任务且收信人有上级（上级代替发起 spawn 的人收汇报）。没有发信人、也没有上级的工作，汇报不会绑定到它上面，所以不算谁在等，也不会因为之后的某份汇报而结束。

证据（`reports[].evidence`）只从汇报正文里抽，不看交接（交接写的是下一步要做的事）：
- 文件路径：绝对路径、`~/` 开头的路径，和带扩展名的相对路径（如 `src/x.py`，行号后缀 `:12` 去掉）。相对路径依次在这几处找，用第一个找到的：会话最近所在的文件夹（`project.cwd`）和它的仓库根目录、会话开始的文件夹（`project.home`）和它的仓库根目录、成员工作的文件夹（`members[].cwd`，`git` 也从它算）和它的仓库根目录；重复的只找一次，每个文件夹的仓库根目录每次运行只问一次 git（`--no-git` 时不问，只找这几个文件夹本身）；哪里都没有时 `resolved` 按第一处写。没有扩展名的相对写法（如 `room/alias`）和不带目录的文件名（如 `README.md`）只有在那里确实存在时才算。每份汇报至多看 100 个路径和 100 个提交 ID。链接（`https://…`）和消息 ID 不算。每条：`kind: path`、`value`、`resolved`、`exists`（`value`、`resolved` 各至多 300 字符，截断时 `value_truncated`）。
- 提交 ID：7–40 位十六进制、同时含数字和字母的词；在发信人的仓库里用 `git cat-file` 查（不问是否在当前分支上）。每条：`kind: commit`、`value`、`exists`。
- `exists` 为 `true`/`false`；为 `null` 表示无法核对（发信人的仓库或工作目录不明，附 `reason`），不等于证实。
- `no_evidence: true`：汇报里没有任何可核对的路径或提交 ID，只是声称。`unverified: true`：提到了，但一个都没在本机找到（不存在或无法核对）。两者都为 `false` 才是 `counts.reports.with_evidence`。本机找到的证据排在前面，所以截到 20 条时找到的不会被截掉；`evidence_found` 是列出的证据里找到的条数，`evidence_truncated` 是没列出的条数，文本里写成 `evidence 1/20 (+1 not listed)`，计数和 JSON 一致。有证据只说明东西存在，不说明它做对了；审计者要自己看提交和文件。

时间：`state_since` 只对静止（`live:idle`、`live:loaded`、`offline`）和受阻（`live:blocked`）的成员给出，取最后活动时间（记录、发信、签到中最晚的）：会话从它做的最后一件事起就一直如此。正在运行的回合何时开始没有记录，`state_since` 为 `null`，并有 `time_in_state` 警告。

停滞：成员有收到而未结束的工作，没有在运行（`live:running` 不算停滞，长时间跑测试的会话可能很久不写记录），并且受阻（`why: blocked`，原因写“blocked (…)”，同时在 `waiting` 里以 `on: input` 列出），或自最老那件工作到达以后（或自它最后一次活动以后，取较晚者）沉默超过 `--stale-after`（`why: quiet`）。

警告代码：`time_in_state`、`no_folder`（不知道工作目录，没有 git，也查不了相对路径）、`no_repository`、`not_probed`（`--no-live`）、`other_machines`（有工作发往或来自别的机器，那边的会话不在包里）、`truncated`、`old_registry`。

上限：成员 200、工作 200、汇报 50、等待 100、停滞 100、每成员签到 10 条、提交 10 条、每份汇报证据 20 条；首行 160 字、签到 300 字、证据值 300 字、受阻证据和探测问题 300 字、汇报正文 1500 字。汇报写什么，包都有界。顶层 `truncated` 写明哪个列表丢了几条。

## 5. worktree、章程与子代理

### worktree 与写入归属

- `spawn --worktree` 只做 `git worktree add`（必要时 `-b <room>/<alias> <base>`），不推送、不合并、不改 git 配置。它把 worktree 根目录加进房间 scope，但不改别的成员的 scope；同一房间的成员仍能读到彼此的 worktree，“谁写哪里”靠任务书和章程约定。
- `leave`、`spawn --replace`、`group archive` 都不删除 worktree 或分支。成员的工作合并后由人或 principal 自己清理：

  ```
  git -C <仓库> worktree remove <worktree 路径>      # 有未提交改动时会拒绝；确认不要后加 --force
  git -C <仓库> branch -d <room>/<alias>              # 未合并时拒绝；确认不要后用 -D
  git -C <仓库> worktree prune                        # 手工删了目录之后清理登记；git 仍登记着已移走的目录时 spawn 报 worktree_conflict，也先运行它
  ```

  房间 scope 里留下的 worktree 路径可用 `group update <room> --scope ...` 去掉（要列出保留的全部 scope）。
- 同一别名再次 `spawn --worktree --replace` 会沿用原 worktree 和分支，新会话接着前一个的工作。

### 角色章程

- 章程是某个角色的常设指令。内置五份：`worker`、`principal`、`secretary`、`reviewer`、`root`（原文在 `src/session_dns/charters/`）。`worker` 章程后面附上该成员 harness 的说明（Claude Code、Codex、agy、DSH 各自怎样扇出子代理），其他章程不附。
- 投递：首条任务的前言里，房间与身份三行之后、任务正文之前，放章程全文，再加一行 `Re-read this any time with: session-dns charter`。所有 harness 都这样投递；首条任务过长改存信时，章程随前言一起存入信件。`--no-preamble` 连章程一起省掉（章程仍记录，`charter` 仍能读出）。不带首条任务的 spawn 不发章程，只记录；`staff` 给每个成员一条首条消息（任务，或开启第一轮的待命便条）正是为此。
- 持久投递：Claude Code 会话（无界面、由 session-dns 运行回合的那种）另把章程写入 `<注册库目录>/claude/<会话ID>.charter.md`，建会话和之后每个回合都带 `--append-system-prompt-file <该文件>`，因此压缩上下文后章程仍在系统提示里。`--front herdr` 的交互 Claude Code、Codex、agy、DSH 只有首条任务里的那份，压缩后要靠 `session-dns charter` 重读。
- 副本：spawn 在会话建成时把章程名和全文记在 `<注册库目录>/members/<harness>-<会话身份的哈希>.json`（不改注册库结构），用了 `--worktree` 时也记下 worktree。副本按会话身份对应：登记失败后用 `join` 认领的会话也读得到；文件里写明会话身份，注册库重建后遗留的旧文件不会被当成别的会话的章程。

### 原生子代理

原生子代理是成员组织里真实的一层：lead → worker → worker 的子代理 → 子代理的子代理。`tree --subagents` 按宿主记录的父子关系把这几层画出来，但它们仍不是成员：session-dns 不登记它们，也不能给它们发信，要和它们打交道只能经过拉起它们的成员。各宿主的父子关系来源：Claude Code 用子代理 meta 中的 `parentAgentId`、`spawnDepth`；Codex 递归 `thread_spawn_edges`；agy 用会话摘要库中的 `parent_conversation_id`。DSH 的子代理目录目前只在宿主内部，bridge 插件没有暴露，所以 DSH 成员不带子代理。
- 本地超时或断连后目标仍可能在运行。`queue_id` 用来核对队列，`turn_id` 和 `client_user_message_id` 用来找到对应的回合和消息。

## 6. 已知限制

以下情形这一版没有处理，使用时要知道：

- 一个命令在检查和写入之间，另一个命令改了同一房间里别名绑定的会话（例如 `join --replace`、`parent`、`leave`），前一个命令可能按旧的绑定写入：任务发给了新会话、子成员挂在刚退掉的上级下、汇报绑定到旧会话的任务上。`staff` 和 `audit` 的运行锁只挡住彼此，不挡普通命令。一个房间的这类命令应由一个协调者依次运行。
- `report --to` 另一台机器上的别名，而那台机器用 `machine add` 登记后还没 `machine check` 过：汇报会送到，但可能不结束对应的任务，下一次汇报又会绑定它。
- 两台机器上原生 ID 相同的两个会话，`check` 和汇报的路由能区分，`digest` 和 `reply` 并非处处能区分：本机同 ID 的成员可能被算上另一台机器的工作、汇报或证据。
- 宿主已经建出会话、但本地记录写不进去时，错误不给出这个会话的 ID，重试会再建一个。
- checkout 钩子运行超过超时、或把分支改了名；scope 是指向 worktree 之外的链接：spawn 报告的分支或登记的 scope 可能和实际不符。
- 子代理多于扫描窗口能读到的数量时，`subagents_running` 可能小于列出的正在运行的行数。
- 这一版之前的构建记下的章程副本不会被读到（已发布的构建都没有写过）。
- 子代理的 `depth` 对所有宿主都从被查询的那个会话算起，不读宿主自己记的嵌套深度。
- 从另一台机器到达的一份汇报，会结束本机发给那个成员的所有未结束条目，任务和问题都算。
- 跨机器时，以及 `ask`：通知失败可能显示为投递失败，尽管信已经存下、对方也读到了；还在本机发件箱里等待的信已经算到达。
- 成员建出时章程副本没写成的，之后的 `staff` 把它当 `existing`，不补发它的首条消息。
- 清单里的 `under` 或 `parent` 已不是成员时，整份清单被拒绝，连不在它下面的成员也不建。
- 别名换了角色时，仍用它原来的章程副本。
