# 状态、作用域与投递语义

## 1. 状态级别（不把文件 mtime 伪装成在线）

- 不加 `--live` 时，只结合 `session-view` 历史时间戳给出：
  - `recent`：最近 24 小时内有 transcript 活动。
  - `unknown`：超过 24 小时或无法读取时间戳。
- 加 `--live` 时，按 harness 探测本地控制面，探测失败会退回 transcript 证据并保留失败原因：
  - **Codex**：通过本地 App Server Unix socket 只读查询 `thread/loaded/list` 与 `thread/read`（不恢复线程）：`live:running`（活动轮次无挂起标记）、`live:blocked`（活动轮次带 `activeFlags`，例如等待审批或用户输入）、`live:idle`、`live:loaded`（已加载、状态未知）、`offline`（`notLoaded`）。
  - **AGY**：有 session-dns 投递的回合在运行时为 `live:running`。否则若当前环境有 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`，直连本机 `ConversationService/GetConversation`：`live:running`（`RUNNING`/`CANCELLING`）、`live:idle`、`offline`（`404 not_found`）。没有这两个变量时，本机有该会话记录为 `live:idle`，否则为 `offline`。这种情况下看不到用户在 agy 里手动发起的回合。
  - **DSH**：若本机安装并启用了 `dsh-bridge` 宿主插件，通过 `dsh-bridge status` 只读查询运行中的 Desktop App / `dsh web`：`live:running`、`live:idle`、`offline`；宿主未开启或插件未挂接时退回 transcript 证据并说明原因。
  - **Kimi**：仅提供 transcript 历史读取，不伪造 `live`。
  - **Claude Code**：仅提供主对话文本的离线读取，不伪造 `live`，因此不能作为 `wait` 的目标。状态卡每次重新读取 transcript，不缓存文本。
- **签到层（`checkin`）独立于实时探测**：只记录你主动写下的 `status_note`（一句话近况）和 `handoff_note`（交接事项），零额外后台模型费用。

## 2. 身份、别名与作用域判定

- 同一主机上，一个原生会话同时最多只属于一个活跃房间；迁移需 `--move`，顶替已有别名需 `--replace`。
- **裸别名**（如 `backend`）仅在调用者自己所在的活跃房间内解析；未命中或未入组时直接报错并列出候选项，绝不跨组盲猜。
- **`check-scope` 四种 verdict**：
  - `match`：所有目标路径/名称均落在当前成员的有效范围内，且不与更具体或同级外部房间冲突。
  - `outside_scope_known_group`：命中了其它活跃房间（含嵌套更深的子房间或同级重叠房间），返回 `conflicts` 与命中房间的队友列表，应停下向用户确认是否发错对话。
  - `outside_scope_unknown`：超出当前范围，且未命中任何已登记房间。
  - `unregistered_self`：当前会话尚未加入任何活跃房间（仍会返回命中房间信息供参考）。
- 显式 `--path` 判定可靠度远高于纯自然语言 `--text`；涉及具体修改时优先传文件路径。

## 3. 投递安全、幂等与崩溃恢复

- **队列优先，绝不 `steer`**：Codex 投递通过 `codex-bridge send --no-wait` 走 `thread/queue/add`，DSH 投递通过 `dsh-bridge send --no-wait` 走 `sessionController.prompt({mode: "queue"})`，均在回合边界排队执行。AGY 投递由后台进程以 `agy --conversation <UUID>` 续接一轮，同一会话的多次投递依次执行；会话正被另一个 agy 进程打开时返回 `target_busy`，不会排队。Kimi / Claude Code 在 V1 诚实返回 `unsupported_send`。
- **跨组护栏**：已入组的调用者向其它房间发消息会被 `cross_group` 拒绝，除非显式传 `--cross-group`。原生 ID 先按本机活跃成员查找，匹配时走同样的校验。无活跃登记的 Codex、DSH 或 AGY 目标可直接发送。调用者应核对完整目标 ID 和任务范围。
- **幂等键（`--idempotency-key`）**：
  - 同一主机上，键、发送者、目标和正文相同，且原回执为 `queued`/`completed`/`stored` 时，返回原回执并标记 `deduplicated`。房间目标按成员记录识别，直发目标按规范化的原生 ID 识别。
  - 同键的发送者、目标、正文或登记关系变化时，报 `idempotency_conflict`。
  - 原回执为 `pending`/`unknown`/`failed`：报 `dispatch_already_attempted`，必须先用 `session-dns dispatches` 与 `session-dns read` 核对现场，再决定是否换新键重发。
  - 桥接前先写入 `pending` 回执。新回执包含 `target_harness` 和 `target_native_id`。直发时 `to_member_id` 为空，登记目标仍保留成员外键。
- **`spawn` 崩溃恢复**：`spawn` 先写入别名预留，再建外部线程，确认 `threadId` 后登记成员并释放预留，最后才派发首条任务。若在建线程后意外中断，残留预留会出现在 `group show <room>` 中；核对原生线程实际状态后，用 `spawn-cancel <room>/<alias> --token <token>` 释放预留，再用 `join` 认领已建线程或重新 `spawn`。
- **等待语义（`wait` / `spawn --wait` / `send --wait`）**：发消息后先落盘入队回执并释放路由锁，再按目标会话状态轮询。短暂启动宽限期用来容纳刚入队到开始执行的延迟。`wait @<room>` 自动跳过自己，`--all` 等全部目标结束本轮，`--any` 在第一个目标结束时返回。判断规则与监督进程相同：harness 报告 `live:running` 时在工作，`live:idle` / `live:loaded` 在见过工作中或启动宽限期过后算结束；harness 报告 `offline`、无法探测或不能探测（如 Claude Code）时由显示该会话的 Herdr / Orca 决定（工作中或停在对话框时继续等，连续两次空闲且见过工作中或已过 20 秒算结束，窗格或终端消失为 `gone`），结果写明 `"observed": "herdr"`。harness 报告 `offline`、本次等待从未见过 live 且没有前端显示时仍会返回，但该目标标为 `"observed": false`，文本输出提示它未被看到运行，终端里承载的会话可能仍在工作。harness 报告 `live:blocked` 或前端报告停在对话框时，`wait` 返回该目标，卡片状态为 `blocked`（需要调用者处理），退出码与正常结束相同，文本输出写明它在等待审批或问题。harness 不能探测且没有前端显示的目标报 `unsupported_wait`。超时退出码为 `1`，连续 3 次探测为 `unknown` 且没有前端显示时报 `wait_probe_failed`。等待结果反映会话状态，具体消息的结果可按回执用 `read` 检查。

- **投递形式与信箱**：每条消息连同正文、kind 和发件人身份写入账本，归属发送时解析出的原生身份。`inline` 把全文排进队列，`check` 不返回它；`wake` 只排一行提示，正文留在信箱等 `check` 读取。提示的路由依次为目标的原生队列、能定位会话的宿主（Herdr、Orca），都没有时为 `stored`。回执的 `delivery_status` 描述提示的投递。原生队列拒绝提示时（例如终端界面占着 Codex 线程，App Server 报 `already has an active writer`），提示改由显示该会话的 Herdr / Orca 键入；都不显示时信件为 `stored`，回执的 `notice.refused` 和 `error` 保留队列的错误，并启动后台唤醒进程稍后再试。队列无法确认（`unknown`）的提示可能已经送达，不经唤醒进程重复。`inline` 全文被队列拒绝、而有前端显示该会话时改存为 `wake` 信件并经前端提示（没有前端显示时任务照旧报错，目标可能根本不存在）；`reply`、`done`、`failed`、`settled` 被拒绝或无法确认时总是改存并提示，回答不会丢失。唤醒进程在队列拒绝后每分钟才再问一次队列，前端每轮都问。`nudge` 走相同的路由。提示送达后未读期间，新信件不再提示（`--rewake` 除外），`nudge` 可补发。`check` 读取后写入 `read_at`，`--peek` 不写；它的输出末尾（JSON 的 `scope`）说明信件来自本机注册库里登记的会话（有来自其他机器的信件时加上 `machine add` 登记的机器），`reply` 写入同一个注册库，不离开这些机器。由有身份的会话发出的 `inline` 任务在正文前加一行 `[session-dns] task <ID> from <发件人>. Answer: session-dns reply <ID> '<text>'. When finished: session-dns report --done '<summary>'.`，再空一行接正文；匿名终端发出的任务没有可回复的对象，不加；`spawn` 的首条任务用自己的前言（`--no-preamble` 时原样排队）。提示推迟时，回执写 `target busy, notice deferred`；若是 harness 拒绝了投递（例如该 Codex 线程已被另一个客户端占用），写 `harness refused (<错误码>: <原因>), notice deferred`，后台仍会重试，但对方不放开线程就读不到。改别名或换房间的会话保留信箱；`--replace` 顶替别名后，新会话读不到旧会话的信件。
- **安静的便条**：`note` 从不提示、从不开启回合，总是以 `form=wake`、`stored` 入库，`wake_count` 为 0，计入 `unread`，下次 `check` 时读到。只是告知近况、不需要对方行动时用 `note`。`question`、`task` 和系统信件照常提示。
- **Claude Code 收件箱**：默认关闭，`SESSION_DNS_HOSTS` 写明 `claude-inbox` 才启用。Claude Code 会把来源未声明权限模式的消息扣下等它的用户批准，除非接收会话自己的设置接受来自其他会话的消息（`crossSessionInbound`）；这由用户在 Claude Code 里决定，session-dns 从不修改这项设置，也不为发送方声明权限模式。启用且接收会话接受这类消息时，提示以一行 JSON 写入 `CLAUDE_CODE_MESSAGING_SOCKET`：空闲会话开始回合，忙碌会话在工具调用之间读到。session-dns 只在启用时记录这个路径。Claude Code 不回执，`queued` 只表示已写入 socket。这是未公开接口，失败时交给下一个宿主或留待 `check`。同一批未读信件再次提示时末尾带 `(notice #N)`。
- **其他机器**：没有服务器，经系统 `ssh` 在对方运行 `session-dns`，多跳由 ssh 配置负责。只有能开 ssh 的一方主动连接，对方给本机的信件留在其发件箱（`sync` 不带参数时向所有登记的机器拉取；对方登记了本机、但推送时 ssh 没能运行命令，信件同样改存发件箱），由 `sync` 或跟进进程（每 15 秒一次 ssh，最长 24 小时，连续 20 次失败后写 `unreachable`）取回。对方用同样的规则（适配器加对方的前端）回答目标状态，`settled` 写明观察位置；写信前再拉取一次，已回复则不写。对方状态无法观察时跟进进程不结束，按 15 秒、60 秒、5 分钟逐步放慢继续拉取，直到收到回复，满 24 小时仍无法观察则不写信关闭。远程 `send` 先在本地记账再在对方投递，同键重试两边都只投递一次。
- **前端宿主**：Herdr 按 agent 会话 ID 在运行中的 Herdr 会话里找到窗格，Orca 只用会话自己记录的 `ORCA_TERMINAL_HANDLE`。提示只在 agent 空闲时键入；agent 正在工作、状态未知或停在确认对话框时不键入，Herdr 报 `agent_prompt_stalled` 或 Orca 只确认收到输入时结果为 `unknown`，不会自动重发。所有宿主都忙时信件为 `stored`，每个目标最多一个后台唤醒进程每 5 秒重试，送达一次提示、没有待提示信件或满 6 小时后退出，日志在 `watch/`。带调用者身份的写命令会记录前端注入的位置变量，`tree` 以 `shown` 显示。
- **完工通知**：`report --done|--failed` 写签到并发 `done`/`failed` 消息：有 `--to` 时发给它；否则调用者收到过的最新一条有发件人的 `task` 或 `question`（拉起时的首条任务除外，拉起之后到达的都算）发给那条消息的发件人，并以 `reply_to` 指向它；再否则发给拉起者。三者都没有时报 `no_parent`，提示用 `session-dns inbox` 查看谁来过信，或传 `--to REF`。开启 `--notify` 时，命令返回后由脱离终端的监督进程（其他机器上的目标由跟进进程）等待目标本轮结束，最长 24 小时。判断规则与 `wait` 相同（见上面的等待语义，两者共用同一实现）：harness 的 live 状态优先，否则由显示该会话的 Herdr / Orca 决定；窗格或终端消失只在本次观察见过它之后记为 `gone`，一开始就找不到时会话可能在消息之前已关闭；远程探测依据注册库里记录的位置判断，经前端送达的提示会记录位置。观察结束后才检查是否已有回复或汇报；只计能到达发件人的回复或汇报（`wake` 信件，或状态为 `queued`、`completed`、`stored`、`fetched`），投递失败的不算。没有时，发件人收到一封 `settled` 信件：
  - 停下：状态为 `idle`、`loaded`、`offline`、`gone` 或 `timeout`，由前端判定时写明观察位置，附末条可见消息（取自会话历史，无论谁观察到结束；远程目标的末条消息在最后一次拉取时由对方给出）。所跟进的消息是 `wake` 信件且仍未读时追加 `Message <id> is still unread.`，从未送达提示时改为 `No notice reached it; message <id> is unread.`（提示结果未确认时为 `Its notice was not confirmed; …`）。
  - 无法观察：探测连续 3 次为 `unknown`、只报 `offline` 且从未见过 live、harness 不能探测且没有前端显示、窗格一开始就已消失，或远程目标满 24 小时仍无法观察时，发一封不声称停下的信：`<目标> cannot be observed after message <id>: <原因>. No stop notice will follow; check with session-dns status <目标> --live or session-dns read <目标>.`（远程目标给出 `session-dns on <机器> -- …`）。幂等键同为 `settled-<dispatch>`，因此每条消息只有一封。
  - 等待审批或问题：Codex 线程处于活动回合且带 `activeFlags`（`live:blocked`），或前端报告停在对话框时，不算结束，只发一次 `<目标> is waiting at an approval or question after message <id>; still watching.`（幂等键 `blocked-<dispatch>`），然后继续观察。
  - 何时启动：`send --notify`、`spawn`（调用者有身份时默认）、`reply --notify`。投递以错误结束但消息可能已到达（`unknown`、`wake_unconfirmed`、远程 `unknown`）时照样启动，错误详情带 `watch`；`failed` 不启动。`--wait` 只有在看到真正的结束时才省掉监督进程：超时、目标未被看到运行（`"observed": false`）或停在审批时仍会启动。`reply` 在回答自己拉起的会话发来的 `question`、`settled` 或 `done` 时默认开启（回答会让它继续工作），其余默认关闭，`--no-notify` 关闭。
- **Codex 未读标记**：`wait` 和监督进程看到正常结束后、无人等待的投递由每个目标一个的后台进程（日志 `watch/read-*.log`）在回合结束后，经 App Server 的 `thread/readState/update` 把 Codex 线程标为已读，前提是每个未读回合都已 `completed` 且由 session-dns 投递的消息开启（账本里的 `client_user_message_id` 或开头的 `[session-dns] `），否则保持未读（主人开启的、失败的、仍在运行或等待回答的回合），`SESSION_DNS_MARK_READ=0` 全部关闭，Codex Desktop 在下次加载线程列表时显示变化。
- **不打断回合**：提示和信件同样只在回合边界排队或留待 `check`，session-dns 从不 `steer` 正在运行的回合。

### Claude Code hooks

不在 Herdr 或 Orca 中的 Claude Code 会话（Claude Desktop、普通终端）没有提示路径。Claude Code 在回合结束时运行 Stop hook，`session-dns hook claude-stop` 借此告诉会话有新信件。它从 stdin 读取 hook 的 JSON，以其中的 `session_id`（`claude:<session_id>`）为收件人，忽略 `--self` 和环境身份。有仍在等待首次提示的未读信件（`form=wake`、未读、非便条、`wake_count` 为 0）时，按前端提示相同的方式计数并输出与前端相同的提示行：输出 `{"decision": "block", "reason": "<提示行>"}`，让会话接着处理。没有提交提示时的 hook：实测中会话回答了用户的提示而忽略附加的提示行，提示却已计数，同一回合结束时的 Stop 便不再拦截，信件没人读；每个回合都以 Stop 结束，提示 hook 没有增益。其他事件名静默以 0 退出。安装片段在没有 session-dns 的机器上也不出错：`"Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]`。发给 Claude Code 会话、没有前端提示路径的信件，回执文本写 `stored; the recipient reads it at its next turn end or check`（JSON 不变）。提示计数后，同一批信件不会再次拦截（`stop_hook_active` 为真时同样如此），`inbox --sent` 显示为已提示。便条不触发提示，但计入条数。hook 只打开一次注册库，不调用适配器或宿主，不创建也不升级注册库；stdin 无效、注册库缺失或版本不同、任何错误都静默以 0 退出，从不让回合失败。

## 4. 创建模型与宿主

Codex 的 `--model` 与 `--effort` 用于 `spawn`，省略时继承本机 Codex 配置。根据任务选择：

| 模型 | 适合的工作 | `--effort` 示例 |
| --- | --- | --- |
| `gpt-6.1-terra` | 截图、界面操作、轻量代码 | `xhigh`、`max` |
| `gpt-6.2-sol` | 常规调查、整理和可验证的实现 | `high`、`xhigh` |
| `gpt-6.3-astra` | 复杂实现、根因追查和冲突证据判断 | `high`、`xhigh` |

Codex 投递使用本机受管 App Server。默认 socket 尚未就绪时会自动启动。受管 daemon 比 Codex CLI 旧且 bridge 调用明确失败时，`session-dns` 确认没有回合在运行后更新 daemon（`codex app-server daemon update --from-cli --yes`）并重试一次。错误信息以 `It was not repaired automatically because …` 结尾时说明未能自动修复：可能有回合在运行、更新失败、更新后仍然失败，或原调用结果未确认，后一种情况要先按回执核对再决定是否重发。显式设置 `SESSION_DNS_CODEX_SOCKET` 时不做自动更新。由桥创建的持久会话即使已卸载，续发时也会在受管 App Server 上恢复。Mac 上其它来源的未加载持久会话走 Desktop 队列，由持有会话的客户端消费。它可能先显示 `offline` 并结束状态等待。出现审批或待处理标记时，在目标客户端核对。

DSH 投递需要本机正在运行的 Desktop 或 Web 宿主，并已启用 Cordis 插件。创建时沿用宿主的默认 preset、模型和推理设置，显式传 `--model` 或 `--effort` 可能更新宿主的默认配置。较长任务可写入受控工作区文件，使用 `--task-file`，或用短消息指明目标文件。

AGY 投递需要本机 `agy` CLI。`spawn --harness agy` 会先跑完一轮只回复 READY 的建会话消息，最长等待 180 秒，`--model` 与 `--effort` 原样传给 `agy` 并用于该会话之后的每一轮。回执为 `queued` 只表示后台回合已取得或排入会话锁，回合的输出在注册库同目录的 `agy/<UUID>.log`，结果用 `read` 核对。

本地超时或断连后，目标仍可能继续运行。已确认的 `queue_id` 可用来核对队列，`turn_id` 和 `client_user_message_id` 可用来定位相应轮次与消息。收到 `unconfirmed` 或 `unknown` 时先结合回执、记录和状态核对，再决定是否重试。
