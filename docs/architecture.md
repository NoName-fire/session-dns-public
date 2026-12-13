# Session DNS 架构

`bin/session-dns` 通过 `argparse` 把 CLI 参数送入 `Service`。服务方法返回可序列化字典，业务错误使用带 `code`、`message` 和 `details` 的 `Error`。一个 Service 持有按需打开的 SQLite 连接，限一个线程使用。外部程序通过参数列表启动，发送给 bridge 的正文走 stdin。 [CLI](../src/session_dns/cli.py) · [Service](../src/session_dns/service.py)

## 存储与生命周期

| 表 | 主要字段 | 约束与含义 |
| --- | --- | --- |
| groups | id, host, name, scopes, description, created_at, updated_at, archived_at | 同一 host 的活动名称唯一。scopes 为绝对路径 JSON 数组，至少一项 |
| members | id, group_id, host, alias, harness, native_id, role, model, scopes, status_note, handoff_note, checked_at, created_at, updated_at, archived_at, spawned_by | 活动 (group_id, alias) 和 (host, harness, native_id) 分别唯一。空 scopes 继承房间。spawned_by 为拉起它的成员行 ID，join 登记时为空 |
| locations | host, harness, native_id, frontend, data, updated_at | 主键为 (host, harness, native_id, frontend)。data 是前端注入的位置变量（JSON），由带调用者身份的写命令尽力更新 |
| machines | host, name, ssh, command, remote_host, created_at, updated_at | 主键为 (host, name)。name 不能是 harness 名或 `self`。remote_host 是对方报告的主机名，由 `machine check`、发送回执或拉取发件箱时填写 |
| checkins | id, member_id, status_note, handoff_note, created_at | 追加历史，与 members 最新卡片同事务更新。一次未填 handoff 的新签到清空卡片旧交接 |
| dispatches | dispatch_id, host, idempotency_key, payload_hash, from_member_id, to_member_id, target_harness, target_native_id, delivery_status, queue_id, turn_id, client_user_message_id, error, created_at, updated_at, kind, form, body, reply_to, read_at, wake_count, woken_at, from_harness, from_native_id, from_host, from_label, target_host, fetched_at, target_machine, target_ref, remote_dispatch_id, remote_status, follow, closed_at | 主机内幂等键唯一。发件人和直发目标的成员行可空。账本保存目标原生 ID、请求哈希和回执。v3 起同时是信箱：body 为正文（v3 之前的行为空），kind 为 task、note、question、reply、done、failed 或 settled，form 为 inline 或 wake，from_harness/from_native_id 记录发件人原生身份，未登记的发件人也能收到回复。v4 起：from_host/from_label 记录其他机器上的发件人及其在那里的别名；form 为 `outbox` 的行发给 target_host 上的会话，等对方取走后写 fetched_at；form 为 `remote` 的行是发往 target_machine 的投递，target_ref 为对方地址，remote_dispatch_id/remote_status 为对方回执，follow 表示有跟进进程，closed_at 表示跟进结束；收到的外来信件的 remote_dispatch_id 是发送方机器上的 dispatch ID |
| spawn_reservations | group_id, alias, token, created_at | 同一房间别名同时只能分配一次。token 标识具体尝试 |
| metadata_cache | path, mtime_ns, size, member_id, data | 联合键，data 包含时间与最多 160 个字符的末条消息摘要。替换同成员的上一次缓存 |

新注册库文件权限为 0600。卡片、缓存摘要和错误回执都可能含私有内容。SQLite schema 版本存放在 `user_version`，未知版本会报错。归档时间和创建时间均为 UTC。归档房间同时停用其全部成员。重用名字会得到新行 ID，历史回执仍指向原成员。成员对房间、投递对成员的外键同时检查记录 ID 和 host。接替已占别名需 `--replace`，迁移另一条活动绑定需 `--move`，同时发生时可指定两者。替换失败会回滚旧绑定。 [数据模型](../src/session_dns/store.py)

同一主机的会话至多参加一个活动房间。DSH 的 `session-` 前缀和 Kimi 的 `session_`、主代理 `/main` 写法统一归一化，Kimi 子代理各有身份。Claude Code 只接受 `claude:<UUID>`，统一为小写。已登记调用者的裸别名只在自己房间内解析，找不到时列出候选供明确选择。原生引用可用于直接查阅，也可用来等待支持实时探测的目标。Codex、DSH 和 AGY 另支持向无活动登记的原生 ID 投递。 [身份与引用](../src/session_dns/identity.py)

## 事务、建会话与恢复

注册库使用 WAL、外键、5 秒 busy timeout。写事务使用 `BEGIN IMMEDIATE`。身份和范围的组合读取在同一个短读快照内完成。状态卡先取成员快照，随后再查外部进程。只读发现使用 SQLite 只读连接；库缺失时使用内存中的空 schema。有活动 WAL 时读取已提交帧，已 checkpoint 的库可以在内存中取快照。目录上的短时 flock 协调 Store 实例开关库，避免探测时新建 sidecar。发现非空 WAL 缺少 SHM 时要求先通过正常读写连接恢复。

打开 v1 库进行写操作时，在一个事务内重建 `dispatches`。升级保留旧列、行顺序、成员外键和原有幂等摘要，并通过成员表回填历史回执的原生 ID。v2 升到 v3 在同一个写事务内用 `ALTER TABLE ... ADD COLUMN` 增加信箱字段、`members.spawned_by` 和信箱索引，并创建 `locations` 表，已有列和表不重复添加，旧行取默认值 `task`、`inline`。v3 升到 v4 同样逐列添加其他机器的字段，并创建 `machines` 表和发件箱索引；v1、v2 走同一条路径一次升到 v4。只读命令仍可直接读取 v1 到 v3，读取前按 `user_version` 判断可用字段，缺少的列按空值读取，v1 和 v2 的未读数按 0 计。

投递从解析目标到记录 bridge 回执持有注册库旁 `.routing-lock` 文件的共享 flock。多个发送可并行，签到与发现可继续。加入、退房和归档需要排他锁，遇到正在投递或修改绑定时返回 `routing_busy`。spawn 的登记阶段等待排他锁。bridge 子进程继承投递锁的文件描述符，CLI 提前退出时，仍在运行的 bridge 继续保护当前绑定。最后一个持有者关闭描述符才释放锁。锁文件保留在原位置，运行中删除它会破坏互斥。该设计适用于受信任用户的单机本地文件系统及通过 Service 发起的更改。

1. `spawn` 验证能力、别名、范围、cwd 和首条任务的跨组许可，先提交别名预留。同名替换保留旧成员，直到新会话已确认。
2. 由对应 bridge 创建会话，只传 cwd、模型等建会话参数。收到创建回执和原生 ID 后，在同一事务中核对预留、归档旧绑定、登记新成员并释放预留。
3. 若有正文，另走普通 send 账本，并核对步骤 2 的成员行 ID，防止别名被接替。首条任务与其他任务一样带 `[session-dns] task <ID>` 头行；默认前言给出身份、角色、队友、范围和签到约定，排在头行之后、正文之前，只在存信时写入正文，`--no-preamble` 可关闭。首次投递失败的错误中含已登记成员。
4. 外部会话创建和 SQLite 无法一起提交。若进程在 bridge 接受创建后崩溃，可能留下无首条任务的原生线程及预留。先运行 `group show NAME`，核实原进程已结束并查 bridge 输出或原生线程列表。确认实际结果后用 `spawn-cancel GROUP/ALIAS --token TOKEN` 释放该次预留，再用 `join` 认领已知线程或重新申请。自动超时抢占会造成重复创建，因此保留预留供核对。如果登记已提交、首条 dispatch 尚未开始，成员会保留，账本中没有该次首条任务。

## 投递、重试与跨组

每次允许执行的投递先提交 `pending`，再由对应 bridge 在轮次边界排队。Codex 调用 App Server 的 `thread/queue/add`，DSH 调用宿主的 `sessionController.prompt({mode: "queue"})`。AGY 没有队列接口，适配器为每次投递启动一个脱离当前命令的回合进程，用会话级 flock 让同一会话的回合依次执行。适配器核对目标及队列回执。已登记调用者向其他房间投递须传 `--cross-group`，无论目标用别名或原生 ID 指定。普通终端可显式选择目标。路由守卫依赖本机可信身份参数，供协作防误发使用。 [Codex Bridge](../bridges/codex-bridge/lib/bridge.mjs) · [DSH 宿主插件](../bridges/dsh-bridge/plugin/index.mjs)

| 状态 | 证据与处理 |
| --- | --- |
| pending | 已持久化投递意图。进程中断可能停在入队前或入队后 |
| queued | 收到目标匹配的队列回执，任务将在回合边界处理 |
| completed | 适配器确认关联 turn 已完成。默认 no-wait 通常返回 queued，账本无后台刷新 |
| failed | bridge 报告明确失败 |
| unknown | 超时、未确认写入或回执无法校验，须对账 |

投递有两种形式。`inline` 把全文交给适配器排队。`wake` 先在同一事务内存入正文，再只投递一行 ASCII 提示，路由按顺序取第一个存在的：目标适配器支持排队时用原生队列；否则询问已启用的宿主能否定位该会话；都没有时状态记为 `stored`。`auto` 在适配器支持排队、正文不超过 4000 字符且目标没有未读 `wake` 信件时取 `inline`，其余取 `wake`。没有任何路由时，`task` 仍报 `unsupported_send`，其他 kind 留信。`note` 不选路由：总是以 `form=wake`、`stored` 入库，不发提示，`wake_count` 保持 0，`--form inline` 报 `invalid_form`；它计入 `unread`，下一条会发提示的信件的提示把它一并算入。`inline` 的非 `task` 消息在正文前加一行来源和回复命令；有发件人身份的 `task` 加一行 `[session-dns] task <ID> from <发件人>. Answer: session-dns reply <ID> '<text>'. When finished: session-dns report --done '<summary>'.`，`spawn` 的首条任务也加，前言排在头行之后（`--no-preamble` 时没有前言）。`check` 的结果带 `scope`，说明信件来自本机注册库登记的会话（有外来信件时加上已登记的机器），`reply` 写入同一个注册库。目标已有提示送达（`wake_count > 0`）且未读的信件时，新信件只入库，除非传 `--rewake`。`nudge` 为全部未读信件补发一条提示，送达后各行 `wake_count` 加一。`delivery_status` 描述提示的投递。宿主按启用顺序逐个尝试：某个宿主送达、失败或无法确认时即停止；所有能定位目标的宿主都返回 `busy` 时记为 `stored`，回执的 `notice` 带 `deferred` 和各宿主的原因，并启动延迟唤醒进程（见“宿主”）。宿主在写事务之外、路由锁之内调用，写事务内再核对目标绑定未变。适配器拒绝提示（明确失败）时，`_hand_off` 改问能定位该会话的宿主；宿主送达即为送达，都不显示时记为 `stored` 并带 `deferred`，启动延迟唤醒进程，回执的 `notice.refused` 和 `error` 列保留适配器的错误。适配器结果未确认（`unknown`）时也先试宿主，但没有宿主显示时仍为 `unknown`，不交给唤醒进程反复重发。`inline` 的全文投递不做这种回退：`reply`、`done`、`failed`、`settled` 被明确拒绝或结果未确认时，以及其他 kind 被明确拒绝且有宿主显示该会话时，该行改为 `form=wake`（正文仍在信箱），再经宿主或延迟唤醒投递提示；没有宿主显示的被拒任务照旧为 `failed`，目标可能不存在。延迟唤醒在适配器拒绝后 60 秒内只问宿主。`nudge` 和延迟唤醒使用同一个 `_hand_off`。

信件归属发送时固定的 `(host, target_harness, target_native_id)`。`check` 用与 `whoami` 相同的调用者身份读取未读的 `wake` 信件，并在同一事务内写入 `read_at`。别名被顶替后，新会话的原生 ID 不同，读不到旧信件；改别名或换房间的会话保留信箱。`reply` 只允许原收件人回复，目标取原信件的发件人原生身份，v3 之前的行退回发件成员行。

幂等键在主机内匹配由发送身份、发送成员行、接收目标和正文共同计算的 SHA-256。kind 不是 `task` 或带 `reply_to` 时，二者也计入摘要，原有回执的摘要不变。`stored` 与 `queued`、`completed` 一样视为已完成，重复请求返回原回执。已登记目标使用成员行，直发使用规范化原生 ID。相同请求已有 `queued` 或 `completed` 时返回原回执并标记 `deduplicated`。同键异请求报冲突，其余已尝试状态均阻止同键再次投递。未指定键时每次生成新 UUID。进程可能在外部接受写入之后、回填账本之前退出，人工确认前应保留原键。守卫拒绝发生在投递之前，此时没有 dispatch 行。

`wait` 在开始时将引用解析为原生会话，随后每轮对每个目标调用与监督进程相同的 `_observation`，并以每个目标一个 `_Watch` 判断是否结束，支持 `--all` 和 `--any`。房间引用 `@GROUP` 会跳过调用者自己。`send --wait` 和 `spawn --wait` 在保存投递回执并释放路由锁后等待，并留出短暂的启动宽限期。返回的 `settled` 表示目标按该规则结束：harness 的 `live:idle`/`live:loaded`，前端判定的 `idle` 或 `gone`（卡片带 `observed` 前端名），见过 live 之后的 `offline`，或从未见过 live 的 `offline`（卡片 `observed` 为 false，结束未被观察到）。harness 与前端都无法显示的目标报 `unsupported_wait`。特定消息的处理结果可结合账本回执与历史记录核对。 [等待与恢复](../skill/references/semantics.md)

## 派生关系与完工通知

`spawn` 在调用者是活动成员时把其成员行 ID 写入新成员的 `spawned_by`，首条任务照常记录发件人身份。`tree` 按 `spawned_by` 组成活动成员的森林，父成员不在所选范围或已退房的成员作为根；节点包含别名、原生引用、角色、近况、未读数、`shown`（记录的前端位置）和最后一次投递状态，`--live` 另查实时状态并用宿主的实时定位替换 `shown`。命令行的 `tree --watch [SECONDS]` 每轮以只读连接重新读取，在终端上用 ANSI 清屏重绘，输出到管道时逐帧追加，`--json` 时每帧一行，Ctrl-C 以退出码 0 结束。

`report --done|--failed` 为调用者写一条签到并发送 `done` 或 `failed` 消息。目标依次为 `--to`；调用者收到的最新一条有发件人的 `task` 或 `question`（幂等键以 `spawn-` 开头的拉起首条任务除外；拉起之后的任务都比拉起新）的发件人，同时以 `reply_to` 指向它，外来发件人走与 `reply` 相同的路径；`spawned_by` 指向的会话，拉起者已退房时按其原生身份投递。都没有时报 `no_parent`，消息提示 `session-dns inbox` 和 `--to REF`。

`spawn`（调用者有身份时默认）、`send --notify` 和 `reply --notify` 在投递回执提交、路由锁释放后启动监督进程；投递以错误结束而回执状态不是 `failed`（`unknown`、`wake_unconfirmed`、远程 `unknown`）时也启动，再把原错误连同 `watch` 详情抛出。`reply` 的默认值：原信件是调用者拉起的会话发来的 `question`、`settled` 或 `done` 时开启，其余关闭。`--wait` 只有在看到真正的结束（未超时、不是 `blocked`、`observed` 不为 false）时才省掉监督进程。启动器以 `python -I -B` 运行本包，经 stdin 接收配置和 dispatch ID，fork 出监督进程后退出；监督进程在新会话中运行，不继承任何多余描述符，输出追加到注册库同目录的 `watch/<dispatch_id>.log`。监督进程、跟进进程和延迟唤醒进程的记录都带 `status`（`started`、`running` 或 `failed`，后者另有 `error`）和 `log`；轮询间隔随任务传入，`SESSION_DNS_HELPER_INTERVAL` 可把它调小，供测试使用。它先用只读连接观察目标，规则与 `wait` 相同，由 `_Watch` 实现，`wait`、监督进程和跟进进程共用：适配器报告 live 状态时由它决定（`live:running` 在工作，`live:idle`/`live:loaded` 在见过工作或启动宽限期过后算结束，`live:blocked` 不算结束）；适配器报告 `offline`、无法探测或不能探测时改问宿主，只有没有宿主显示该会话时，`offline` 才在此前见过 live 状态时算停下，否则无法观察（`offline_unobserved`）。宿主的只读查询为 `Host.state(native, recorded)`，返回 `working`、`idle`、`blocked`、`gone` 或 None（不显示该会话或无法判断）：Herdr 取定位扫描中该会话窗格的 `agent_status`（`done` 算 `idle`；完整扫描中找不到、而本进程曾定位到或注册库记录了它的 Herdr 位置时为 `gone`，因此每次调用都是新进程的远程探测也能报告 `gone`；每轮只读一次快照），Orca 对记录的终端执行 1 秒的 `terminal wait --for tui-idle`（满足为 `idle`，超时为 `working`，`terminal_handle_stale` 或 `terminal_not_found` 为 `gone`），Claude Code 收件箱返回 None。监督进程每 5 秒查询一次，第一轮没有宿主显示该会话时无法观察（`unsupported_wait`）；连续两轮 `idle` 且此前见过 `working` 或距投递已过 20 秒时视为停下，`gone` 只在本次观察已经见过前端显示该会话之后才算结束；第一次看到就是 `gone` 时无法观察（`closed_unobserved`），`wait` 返回 `gone` 并标 `observed: false`。第一次看到 `live:blocked` 或宿主的 `blocked` 时，记一行日志并发一封幂等键为 `blocked-<dispatch_id>` 的 `settled` 信件说明目标在等待审批或问题，然后继续观察。总时限与注册库检查不变，每轮都读一次注册库。观察结束后才检查目标在该 dispatch 之后是否已向发件人发过 `done`、`failed` 或回复了该 dispatch（回复常是回合的最后一步）；只计能到达发件人的行（`wake`，或状态为 `queued`、`completed`、`stored`、`fetched`），这条规则由监督进程和跟进进程共用。没有汇报时，以目标身份向发件人发送 `form=wake` 的 `settled` 信件，幂等键为 `settled-<dispatch_id>`：停下时写明谁停了、状态（`idle`、`loaded`、`offline`、`gone` 或 `timeout`）、观察位置和会话历史里的末条消息摘要（无论是适配器还是宿主判定的结束）；无法观察时（上面的各个错误码，以及 `wait_probe_failed`）写明无法观察的原因、不会再有停下通知以及如何自己查看。所跟进的 dispatch 是 `wake` 且 `read_at` 为空时，正文追加仍未读（`wake_count` 为 0 时说明没有提示送达，状态为 `unknown` 时说明提示未确认）。`Service.supervise` 可在进程内直接调用。监督进程、延迟唤醒进程和跟进进程从不创建或升级注册库：它们以不升级模式打开，每次读写前确认文件仍是打开时那一个且 `user_version` 等于本版本的 schema 版本，否则（文件消失、被替换或已是别的版本，例如安装器回滚恢复了旧库）不写任何内容，记一行 `registry_changed`（带看到的版本）后退出；交互命令仍在首次写入时升级。

## 宿主

`hosts.Host` 定义 `locate(native, recorded)`、`wake(native, text, where)` 和 `annotate(native, tokens, recorded)`。`recorded` 是该会话在 `locations` 表中的记录，`where` 是 `locate` 的返回值。`wake` 返回 `queued`、`busy`（未键入任何内容）、`unknown` 或 `failed`；带 `unlocated` 的失败按未定位处理，带 `forget` 时服务删除该宿主的位置记录。宿主类的 `HARNESSES` 限定记录位置的调用者 harness。宿主类的 `OPT_IN` 表示只有 `SESSION_DNS_HOSTS` 写明时才使用并记录位置。`hosts.enabled(config)` 在 `SESSION_DNS_HOSTS` 未设置时返回找到可执行文件的 `herdr`、`orca`，设置时按其顺序返回，空值停用，未知名称报 `unknown_host`。`send`、`check`、`join`、`leave`、`report` 之后，服务尽力调用 `annotate`，传入 `dns`（别名引用）、`unread` 和 `parent`（拉起者别名），宿主异常不影响命令结果。 [宿主接口](../src/session_dns/hosts/__init__.py)

经宿主送达的提示会把该宿主定位到的位置（Herdr 的 `pane_id` 与 `session`，由 `Host.location(where)` 给出）合并写入 `locations`，每次送达都刷新，因此目标机器上即使会话从未在带位置变量的环境里运行过命令，也有可供之后判断 `gone` 的记录。位置记录：`Service` 第一次打开可写注册库时，如果调用者身份来自环境（未传 `--self`），就把各前端的环境变量写入 `locations`，值未变时不写。只读命令、v3 之前的注册库和没有调用者身份的命令不写。Herdr 文档列出 `HERDR_PANE_ID`、`HERDR_WORKSPACE_ID`、`HERDR_TAB_ID`；`HERDR_SESSION` 未写进文档，但 Herdr 0.9.5 在每个窗格中设置为会话名，只用来优先查找该会话。

Herdr 宿主只调用官方 CLI，每次调用都有超时。`locate` 读取 `herdr session list --json`，对每个运行中的会话执行 `herdr --session NAME api snapshot`，在 `result.snapshot.agents` 中找 `agent_session.kind == "id"` 且值与原生 ID 相同（不区分大小写）的 agent。记录的窗格只是线索：它必须仍在同一会话、没有报告其他会话 ID，且 agent 种类与 harness 相符。`wake` 只对 `idle` 或 `done` 的 agent 执行 `herdr --session NAME agent prompt PANE TEXT --wait --until working --timeout 8000`；`working`、`unknown` 和 `blocked` 直接返回 `busy`。错误 `agent_blocked` 映射为 `busy`，`agent_prompt_stalled` 和 `timeout`（文本已写入）映射为 `unknown`，其他为 `failed`。`annotate` 用 `pane report-metadata PANE --source session-dns` 写入 `--token`，`unread` 写成 `N new`（侧栏把原值显示在别名旁），空值和 `unread` 为 0 时用 `--clear-token`。 [Herdr 宿主](../src/session_dns/hosts/herdr.py)

Orca 宿主只依据记录的 `ORCA_TERMINAL_HANDLE`。`wake` 先执行 `orca terminal wait --terminal H --for tui-idle --timeout-ms 3000 --json`，未在时限内空闲为 `busy`；再执行一次 `orca terminal send --terminal H --text TEXT --enter --wait-submit 10 --json`。回执阶段含 `turn_started` 为 `queued`，只有 `input_accepted` 为 `unknown`；错误 `agent_prompt_blocked` 为 `busy`，`terminal_handle_stale`、`terminal_not_writable` 为带错误码的 `failed`。宿主从不自行重发。`annotate` 不做任何事。 [Orca 宿主](../src/session_dns/hosts/orca.py)

延迟唤醒：`Service.wake_later(target)` 在注册库旁的 `<db>.wake-<hash>.lock` 上取非阻塞 flock，保证每个目标只有一个唤醒者。它每 5 秒检查一次，等待期间不持有路由锁；只有找到路由时才取共享路由锁，重新读取未读信件并投递一条汇总提示。送达后，所有首次被提示的未读信件（`note` 除外）按即时提示的方式更新 `delivery_status`、`wake_count` 和 `woken_at`，再检查一次：投递期间到达、发现唤醒者在运行而没有另起进程的信件，由它继续等待并提示；`unknown` 或 `failed` 同样记录后退出。没有待提示的信件、超过 6 小时、注册库文件已不存在或目标既无队列又无宿主时退出。`_start_waker` 用与监督进程相同的启动器在新会话中运行它，锁已被占用时直接返回 `running`，日志写入 `watch/wake-<hash>.log`。

Claude Code hook：`session-dns hook claude-stop` 在 `main` 解析参数之前处理（其他事件名静默以 0 退出；曾有的 `claude-prompt` 已移除，它计数的提示可能被本回合忽略，使同一回合的 Stop 不再拦截），从 stdin 的 hook JSON 取 `session_id` 作为收件人。`Service.hook_notice` 以不升级模式打开注册库（与后台进程相同，文件缺失或版本不同时静默结束），在一个写事务里选出仍待首次提示的未读信件（规则同 `_pending_notice`），把其中 `stored` 的改为 `queued`，执行 `_COUNT_NOTICE`，返回 `_notice` 构造的提示行；没有要提示的信件时，同一事务里给该会话已读、未关闭的 `wake` 任务和问题写 `closed_at`（`_end_read_work`：读到它们的回合已结束），`ask --dispatch` 据此给出 `settled-no-reply`，等待回答的监督进程据此提前发信。不调用适配器和宿主，不启动后台进程。CLI 把提示行包装为 Stop 的 `decision: block`，任何异常都静默以 0 退出。

Claude Code 收件箱宿主（`claude-inbox`）默认关闭，只在 `SESSION_DNS_HOSTS` 写明时使用，写在列表中的位置决定尝试顺序。原因是Claude Code 会把来源未声明权限模式的消息扣下等它的用户批准，除非接收会话自己的设置接受来自其他会话的消息（`crossSessionInbound`）；这由用户在 Claude Code 里决定，session-dns 从不修改这项设置，也不为发送方声明权限模式。这时写入成功而模型收不到，批准对话框还会打断用户。启用且接收会话接受这类消息时，空闲会话开始新回合，忙碌会话在工具调用之间读到提示。它只服务 `claude` 会话。宿主启用时，Claude Code 调用者运行带身份的写命令且设置了 `CLAUDE_CODE_MESSAGING_SOCKET`，`locations` 只记录 `{"socket": 路径}`，未启用时不记录；该族其他变量（包括令牌）从不读取。`locate` 要求记录的路径存在且是 socket，返回值和回执只含文件名。`wake` 以 3 秒超时连接，写入一行 `{"type": "user", "message": {"role": "user", "content": "<cross-session-message from-name=\"session-dns\">\nTEXT\n</cross-session-message>"}, "from": "session-dns"}` 后关闭，成功为 `queued` 并带 `"receipt": "none"`：Claude Code 不回执，`queued` 只表示已写入 socket。从不返回 `busy`。这是 Claude Code 未公开的接口：任何失败都按未定位处理，连接被拒或文件不存在时删除该记录。 [Claude Code 收件箱宿主](../src/session_dns/hosts/claude_inbox.py)

宿主依次尝试：送达即停止；`unknown` 也停止，因为文本可能已显示；`busy` 和失败让下一个能定位目标的宿主尝试。最后有宿主忙时记为延迟唤醒的 `stored`，否则有失败时记为 `failed`，只有未定位的失败时记为 `stored`。每次送达的提示给目标的所有未读非便条信件 `wake_count` 加一；同一批未读信件的下一条提示序号为其中最大的 `wake_count` 加一，大于 1 时提示行末尾加 `(notice #N)`，避免 Claude Code 把重复的相同消息丢弃。

## 其他机器

没有服务器或守护进程。每台机器用自己的注册库和路由投递本机会话，另一台机器经系统 `ssh` 运行 `session-dns` 到达：`ssh -o BatchMode=yes -o ConnectTimeout=15 DEST -- CMD ARGS…`，参数逐个按远端 shell 引用，正文经 stdin，结果为 stdout 上的 JSON，每次调用都有超时。用户、密钥、`ProxyJump` 跳板链和连接复用全部来自 ssh 配置，多跳无需 session-dns 参与；ssh 不会提示，session-dns 不写 ssh 配置。`SESSION_DNS_SSH` 替换 ssh 可执行文件。ssh 退出码 255 表示命令没有运行，报 `machine_unreachable` 并原样给出 ssh 的错误；命令开始后超时为未确认。 [传输](../src/session_dns/remote.py)

另一台机器需要本版本的 `session-dns`。`version` 返回主机名、schema 版本和功能列表，`machine check` 据此记录 `remote_host`，并列出对方缺少的 `remote-send`、`outbox`；没有 `version` 命令的旧版本按缺少全部功能报告。

`MACHINE:REF` 的第一段是已登记的机器名时为远程地址；不是机器名但形如 `HOST:harness:原生ID`、且本库收到过该外来身份的信件时，指向那个外来身份。只有能开 ssh 的一方主动连接：

1. 发出：`send` 在本地写一行 `form=remote`、`pending` 的投递（幂等键只记一次），再在对方运行 `send REF - --idempotency-key KEY --from-host 本机主机名 --from HARNESS:ID --from-dispatch 本地ID [--from-label 别名] --json`，正文经 stdin。对方以外来身份 `(来源主机, harness, 原生ID)` 存信并按自己的路由投递，`from_member_id` 为空，跨组守卫不适用。对方回执写回本地行。ssh 未运行命令或对方拒绝时为 `failed`，超时或无法解析的回答为 `unknown`；同键重试在本地复用原行，在对方被幂等键去重。远程目标不支持 `--wait`，`spawn`、`status` 等其他命令对远程地址报错并指向 `on`；`nudge` 和 `wait` 报 `… is not available for a session on another machine`，因为它们根本不经 ssh。
2. 发件箱：收件人是外来身份（回复外来信件、`report --to HOST:harness:原生ID`）且本机没有登记那台主机时，信件存为 `form=outbox`、`stored`。登记了那台主机时先经 ssh 推送；ssh 没能运行命令（`machine_unreachable`，对方什么也没写）时，该行改为 `form=outbox`、`stored`，`error` 保留 ssh 的错误，等对方的跟进进程或 `sync` 取走。`outbox --for-host HOST` 只读列出未取走的信件，`--ack ID` 标记取走（状态 `fetched`），`--probe HARNESS:ID` 同时返回本机会话的状态：`observed` 给出与本机监督进程相同的组合观察 `{adapter, host, host_state, window, on}`（适配器不是 live 状态时才查询本机宿主，`on` 为本机主机名），`states` 仍给出一个状态词供旧版本读取（宿主的 `working`/`blocked` 和适配器的 `live:blocked` 映射为 `live:running`，`idle` 为 `live:idle`，`gone` 为 `offline`）。能读到会话历史时，`observed` 另带该会话末条可见消息的 `snippet`。先探测、后读发件箱，因此停下之前写好的回复会在同一个回答里。
3. 拉取：`sync [MACHINE...]`（默认为所有登记的机器）调用对方的 `outbox`，把每封信件以幂等键 `import:<对方主机>:<对方ID>` 存为本机收件人的 `wake` 信件并按本机路由提示，重复导入不产生新行，然后确认。`reply_to` 若指向本机发出的投递就映射回本地 ID。导入的 `done`/`failed` 结束发往该会话的远程投递。回复导入信件时经 ssh 送回，并带上对方的原 ID 作为 `--reply-to`。
4. 跟进：调用者有身份时远程 `send` 默认 `follow=1` 并启动跟进进程（`--no-notify` 关闭）。每台机器只有一个（注册库旁 `<db>.follow-<hash>.lock`），日志在 `watch/machine-<名称>.log`。每轮一次 ssh：确认上一轮导入、拉取新信件并探测各目标的状态，默认每 15 秒一轮，不持有路由锁。跟进进程按 `observed` 用与本机监督进程相同的规则判断每个投递：目标汇报或回复了该投递后不写信即结束；适配器连续两轮处于 `live:idle` 或 `live:loaded`，或对方宿主按上述空闲规则判定停下，或宿主报告 `gone`，或此前见过 live 状态后连续两轮 `offline` 时视为停下。写 `settled` 之前再拉取一次发件箱（同时探测该目标，取对方给出的末条消息摘要附在信中；旧版本不给时省略）并重新检查是否已回复，回复在两次拉取之间到达时不写信。第一次看到目标在等待审批或问题时，同样发一封 `blocked-<dispatch>` 信件后继续跟进。由宿主观察到的停下写明观察位置，例如 `stopped (idle, observed in herdr on B)`。对方状态无法观察（没有宿主显示且未见过 live，或状态未知）时不结束，按退避间隔继续拉取直到收到回复：投递后前 5 分钟每 15 秒，之后到 1 小时每 60 秒，再之后每 5 分钟。投递超过 24 小时时，可观察的目标写 `timeout`，无法观察的投递写一封说明无法观察、不会再有停下通知的 `settled`（附 `session-dns on 机器 -- status|read` 的查看方法），并记一行 `unobserved` 日志。连续 20 次调用失败时给每个未结束投递写状态为 `unreachable` 的 `settled`。没有未结束投递且没有待确认的导入时退出：最后一次确认之后重新读取未结束投递，确认期间新加入的跟进投递由同一个进程接着处理。`Service.follow` 可在进程内调用，间隔、失败上限、时钟和退避表可注入。
5. 查看：`on MACHINE -- COMMAND` 只允许 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches`、`inbox`，原样转发输出和退出码，其他命令报 `not_remote_readable`。`read MACHINE:REF` 与 `search MACHINE:REF QUERY` 经同一条只读路径取 JSON，续页命令加上机器前缀。本机 `tree` 把会话发往其他机器的目标列为叶子（每个会话一个，带最后状态）。

限制：对方无法推送，邮件要等发起方拉取；需要交互登录的跳板机要先有已打开的复用连接。

## 状态、能力与本机协议

| 接口 | 实现和证据 |
| --- | --- |
| SessionView.find/info/read/page/search | 统一使用 `--format json`。find 读 candidates；info 提取 path、last_time 或 view_last_time；read 读 messages，search 读 matches；page 传 `--view`、`--index`、`--line`、`--last` 或上一页的 `--cursor`，cursor 的答复也须是同一会话。校验 harness 和完整目标，保留歧义错误。读页与搜索传调用者的 cursor scope，字符受限的身份使用确定性散列 |
| HarnessAdapter | `supports_spawn`、`supports_send`、`supports_probe`、`spawn(cwd, model, effort, name=…)`、`send(native_id, text, routing_fd=…)`、`probe(native_id)`。类标志说明该宿主每个会话都能做什么；`session_supports(native_id, capability)` 回答某一个会话此刻能否 `send`、`late_notice`、`probe`，默认取类标志，服务对具体目标一律经它判断（`_can`），所以 Claude Code 只有 session-dns 新建的会话走适配器。新增 harness 实现后在工厂登记。能力缺失返回结构化错误 |
| Codex | 在 Unix socket 上向 `/` 发 HTTP WebSocket Upgrade，核验 101 与 accept。客户端掩码，文本帧携带 JSON-RPC 2.0，支持分片和 ping/pong。发送 `initialize`（experimentalApi）、`initialized` 通知，分页 `thread/loaded/list`，再 `thread/read`（includeTurns=false）。线程为 notLoaded 时再读 `thread/queue/list`（limit=1）和 `thread/turns/list`（limit=1，itemsView=notLoaded）。只读探测不恢复线程。创建和发送均由 bridge 负责。socket 为 `CODEX_HOME` 下的默认路径时不向 bridge 传 `--socket`，由 bridge 自行选择并在需要时启动受管 daemon。bridge 报告明确失败，且 `packages/app-server-daemon/current/bin/codex --version` 低于 PATH 中 `codex` 的版本时，适配器先确认已加载线程都处于 idle 或未加载，再运行 `codex app-server daemon update --from-cli --yes` 并重试一次。结果未确认的失败、无法检查的 App Server、更新失败或重试再次失败都不再重试，原错误附上版本说明和未修复的原因。`app_server_report()` 供部署工具读取 socket、监听状态、两个版本和建议 |
| AGY | 创建运行 `agy [--model M] [--effort E] --output-format json -p=<首条消息>`，从 JSON 结果取 `conversation_id`，并在注册库同目录的 `agy/<UUID>.json` 记录 cwd、模型和档位。投递启动共用的 `_cli_turn.py`（客户端在 `_cli_session.py` 的 `DetachedTurns`，agy 与 Claude Code 只给出一轮的 argv）：它取得 `agy/<UUID>.lock` 或排在其后，报告 `running` / `waiting` 后转入后台，以记录的目录和参数运行 `agy --conversation <UUID>`，输出写入 `agy/<UUID>.log`。回合进程不继承路由锁。回执的 `queue_id` 与 `clientUserMessageId` 由适配器生成。`~/.gemini/antigravity-cli/presence/<UUID>.lock` 被其他 agy 进程持有时拒绝投递。探测先看回合锁；环境带语言服务器地址与 CSRF token 时，带 CSRF 头经 loopback 直连 POST `/product.v1.ConversationService/GetConversation`，验证返回 Conversation 的 id 和 state.runState，禁用代理转发与重定向；否则按建会话记录或 `~/.gemini/antigravity-cli/conversations/<UUID>.db` 是否存在判断 |
| DSH | 通过 session-view 读取历史。创建、排队和实时探测经由 `dsh-bridge` 连接本机 DSH 宿主的 Cordis 插件。适配器校验会话与 `requestId`，将 `requestId` 归入账本的队列与消息标识 |
| Kimi | 通过 session-view 读取历史及记录时间 |
| Claude Code | 在进程内离线读取 `CLAUDE_CONFIG_DIR`（默认 `~/.claude`）下 `projects/*/<UUID>.jsonl` 的主对话，不经过 session-view。配置目录本身（及其上级）里的符号链接先按 Claude Code 的方式解析一次，解析结果须是当前用户的目录，途经的链接和结果的上级须属于当前用户或 root；然后从解析后的路径逐级以不跟随符号链接的方式打开目录和文件，`projects` 以下的链接仍被拒绝，不进入子代理目录，同一 UUID 出现在多个项目目录时报歧义。沿 `parentUuid` 取文件中最新的对话分支；走到压缩边界（`compact_boundary`，没有 `parentUuid`）时接着读它之前的链：`logicalParentUuid` 在文件里时从它开始，否则从边界之前最后写入的叶子开始，之前没有记录时加一行 `gap`。每次压缩成为一条 `kind: compaction`、角色 `summary` 的记录，正文是紧随边界的 `isCompactSummary` 摘要（去掉整段注入块，残留的私有标记截断其后内容）；按角色、时间和正文相同去重，压缩后原样重挂的消息只列一次。只保留用户与助手的文本块，丢弃工具调用与结果、思考、元消息、侧链以及带注入标记的文本块。结果带快照 SHA-256，按字符预算分页，续页时核对快照。`read` 的分页在 [reading.py](../src/session_dns/reading.py)：提纲、`--first`、`--from INDEX [--count N]`、`--last`，每页最多 `--budget-chars` 个字符，`--pages K` 连取 K 页。Claude Code 的提纲序号就是消息序号，续页为 `--from K [--offset C] [--count M] --snapshot S`（K 是页停下的消息，C 是已显示的字数）。session-view 的提纲序号包含压缩行，与正文序号不同，所以 `--from` 先以 `--view outline --index N` 取该行的源行号，再以 `--line` 读正文；续页为 `--cursor T [--count M]`，`--count` 记剩余条数，被截断的那条不重复计数。结果的 `next` 是引用之后的参数，服务以调用时的引用拼出 `next_command`。`MACHINE:REF` 经 `remote.json_call` 在对方运行同样的 `read`/`search`，再在 `next_command` 前加回机器名；`json_call` 把 `--json` 放在命令词之后，参数以 `-- REF QUERY` 结尾时也成立。其他会话只读。`spawn` 自己生成 UUID，以 `claude -p --session-id <UUID> [--model M] [--effort E] [-n NAME] --output-format json -- <首条消息>` 创建，在注册库同目录的 `claude/<UUID>.json` 记录 cwd、模型和档位；有这份记录的会话才接受投递、延迟提示和探测，每轮以 `claude -p --resume <UUID> … -- <文本>` 在记录的目录运行，回合锁、日志和提示标记同 AGY，回合进程不继承回合锁（hook 或 MCP 留下的后台进程不会让会话一直显示运行中）。环境去掉各宿主的会话身份变量、`CLAUDECODE`、`CLAUDE_PID`、`CLAUDE_EFFORT` 和 `CLAUDE_CODE_*`、`CLAUDE_AGENT_SDK_*`。配置目录 `sessions/<pid>.json` 中有进程仍在的同一 `sessionId`、且没有 session-dns 回合持锁时，视为被其他 Claude Code 进程打开：`session_supports` 为否，投递走原来的信箱与提示路线 |

`status` 和 `whoami` 加 `--live` 才访问实时端点。Codex 已知 active 且无待处理标记为 `live:running`，带 `activeFlags`（如等待审批或用户输入）为 `live:blocked`，idle 为 `live:idle`，仅确认加载或状态未知为 `live:loaded`，notLoaded 为 `offline`。notLoaded 的线程由另一个进程占着并在工作时为 `live:running`：队列里有消息在等，或最新回合没有结束时间且开始未满 24 小时。本 App Server 把这样的回合读成 interrupted，真正被中断的回合带结束时间。App Server 没有这两个方法时仍为 `offline`。AGY 有 session-dns 回合在运行时返回 `live:running`。语言服务器的 RUNNING 和 CANCELLING 返回 `live:running` 并说明原因，IDLE 返回 `live:idle`，接口明确报告会话不存在时返回 `offline`。没有语言服务器信息时，本机有该会话记录为 `live:idle`，否则为 `offline`。DSH 宿主可返回 `live:running`、`live:idle` 或 `offline`。这些状态描述被查询的本地服务。探测失败保留来源和原因，并退回 transcript 证据。过去 24 小时内的记录为 `recent`，缺少可信时间或更旧为 `unknown`。文件 mtime 只用于缓存失效。缓存命中还要求 size、mtime_ns 匹配且获取未满 60 秒，限制新增日志分支导致的陈旧窗口。checkin 是独立的自报层。Claude Code 成员的状态卡每次重新读取 transcript，文本不进入 `metadata_cache`，配置目录也在每次调用时解析。Claude Code 调用者读取其他 harness 时，传给 session-view 的 cursor scope 为 `manual:dns-claude-<UUID>`。

`suggest` 根据 cwd、Git 根目录及 `session-view find` 返回房间与未登记会话。各次查找共用超时预算，失败和截断由 `warnings`、`truncated` 和 `discovery_complete` 报告。支持子代理筛选的 session-view 可通过 `--include-subagents` 扩大宽泛查找范围。完整 ID 仍用于精确查找。 [会话发现](../src/session_dns/adapters/session_view.py)

## 路径与房间判定

显式路径按当前工作目录展开，解析已存在的符号链接，规范化缺失尾部与 `..`。包含关系按路径组件判断，已存在部分还可按文件系统身份匹配大小写变体。已登记的目录事后被换成符号链接不会把范围转移到链接目的地。成员窄范围必须位于房间范围内，修改房间范围会重新检查已有成员。Git 根用于发现候选，范围判定沿用登记的具体子树。工作树可以作为不同范围各自登记。 [路径判定](../src/session_dns/scope.py)

多个目标须逐个匹配。其他房间更深的范围优先，被两个同样具体的房间覆盖也要人工确认。同组内超出成员窄范围且无其他房间命中时为 `outside_scope_unknown`。未登记调用者仍得到命中房间、目录和队友。文本识别房间名及显式绝对路径、`~/`、`./`、`../`，可识别引号中的路径。自然语言无法穷尽 shell 变量、别名或间接路径，实际工作前应优先用 `--path`。判定针对当时的注册库和文件系统，后续替换符号链接仍可改变实际目的地。
