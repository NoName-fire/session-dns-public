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
- `note` 不提示、不开启回合，以 `wake`、`stored` 入库，计入 `unread`。
- 结果为 `unknown` 的提示可能已送达，不会自动重发。
- 有身份的会话发出的 `inline` 任务开头有一行 `[session-dns] task <ID> from <发件人>`，写明回复和汇报的命令。`spawn` 的首条任务也一样，可以 `reply`；头行之后是前言（房间、身份、范围、队友和签到约定），再是任务，`--no-preamble` 只去掉前言。记录的正文只有任务；首条任务改为存信时，正文带上前言。没有身份的调用者拉起的会话没有头行，前言里写明怎样 `report`。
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
- `report` 写签到，并把 `done` 或 `failed` 发给：`--to`；否则拉起之后收到的最新一条有发件人的 `task` 或还没得到回答的 `question` 的发件人；再否则上级（拉起者，或用 `parent`、`--parent` 指定的成员）。都没有时报 `no_parent`。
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
  - `ask` 得出不会再变的结论后，这条消息不再出现在 `tree` 的 `in_flight` 里。
- 监督进程（其他机器上的目标由跟进进程）最长观察 24 小时。结束后若目标没有能到达发件人的汇报或回复，发件人收到一封 `settled` 信件，写明状态、观察位置、消息是否仍未读和末条可见消息。
- 无法观察时先等 15 分钟回复或汇报；期间 Stop hook 表明读到这封信的回合已结束时，立即发信说明对方读了信、回合结束而没有回复或汇报。都没有时只发一封信，说明不会再有停下通知。每条消息最多一封 `settled`（幂等键 `settled-<dispatch>`），停在审批时一封提醒（`blocked-<dispatch>`）。
- 监督进程在 `send --notify`、`spawn`（调用者有身份时默认）和 `reply --notify` 时启动；结果为 `unknown` 时也启动，`failed` 不启动。`--wait` 看到真正的结束时不启动。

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
- 本地超时或断连后目标仍可能在运行。`queue_id` 用来核对队列，`turn_id` 和 `client_user_message_id` 用来找到对应的回合和消息。
