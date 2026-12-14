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
- `charter [<地址>]`：打印调用者（或 `<地址>` 所指成员）的章程全文，就是 spawn 时给它的那份；文本模式只输出章程本身，便于会话重读。JSON 为 `{"ref", "role", "charter", "text", "source"}`：`source` 为 `spawn`（spawn 时记下的副本）、`role`（没有副本，但角色是内置章程名，例如用 `join --role principal` 登记的成员）或 `null`（没有章程，文本输出 `<room>/<alias> has no charter.`）。`--charter-file` 的副本在原文件移动或删除后仍可读出。另一台机器上的成员用 `session-dns on <机器> -- charter <room>/<alias>`。`charter --list` 列出内置章程，每行 `名称 | 第一句`。

## 团队

多层团队（principal、worker、secretary）的做法见 [团队](teams.md)。

- `staff <清单>|- [--dry-run] [--jobs N]`、`staff --template`：按一份 JSON 清单建房间、按层级逐个 spawn 成员（同层最多 `--jobs` 个并行，默认 3），把结果并入 `<注册库目录>/teams/<room>.json`。`--template` 打印一份示例清单；`--dry-run` 只读，列出每个成员会用的 spawn 参数和团队文件（`files`）。可重复运行：已有且宿主、角色一致的成员为 `existing`（团队文件保留第一次记下的状态和 `spawned`），不一致、或别名现在绑定的会话不是团队文件记下的那个时为 `differs`（不改成员，也不改团队文件，什么都不发）；有成员失败或 `differs` 时退出码 1，它们的下属记为 `skipped`。首条消息只欠给 `staff` 用 spawn 建出的成员：它的幂等键是 `staff-first:<room>/<alias>:<原生 ID>`，spawn 建会话时把这个键和章程副本记在一起。账本里没有这个键（或它的重发 `<键>:again-<n>`）的已到达信件时，重跑先补发（结果带 `first_prompt: resent`），发件人是成员登记的上级，不论这次是谁运行 `staff`；登记的上级已不在，或按建成员时的规则已不合格（秘书的上级如今在被审计的团队里，或上级是秘书）时，该成员为 `skipped` 并写明原因，什么都不发。登记之后、发出之前被打断的运行，由下一次运行补完。不是 `staff` 建的成员（手工 `join` 的）从不收到首条消息。房间设置（`under`、`contract`、`reports`、`lang`）在团队文件新建时写入，之后的清单给了不同的值也不改，结果的 `room_settings` 列出这些字段（文本 `room: differs (…)`），退出码 1。团队文件新建时还记下房间的注册 ID 和契约、报告目录、看板、决策日志、交接目录的绝对路径，之后改房间的 scope 不会让这些路径变；`under` 和每个成员的 `parent` 记成完整地址 `<room>/<alias>`，旁边记它当时的会话（`under_native`、`parent_native`）。团队文件记的房间 ID 不是现在同名房间的 ID 时（旧房间归档、又建了同名房间），它不属于这个房间：`staff`、`audit`、`digest` 都当房间没有团队文件，`staff` 新建一份，旧文件改名为 `teams/<room>.json.room-<旧 ID>` 留在旁边。`contract`、`reports` 的默认值在房间第一个 scope 下的 `.team/CONTRACT.md`、`.team/reports`，不按清单的 scope。`under` 不能是秘书；秘书的上级不能是本房间成员，也不能在任何本房间成员之下（跨房间）。房间已有活跃的秘书时，清单里别名不同的秘书为 `skipped` 并写明原因，`staff` 从不建第二个秘书。没有任务的成员收到一条待命便条（仍开启它的第一轮，不需要汇报）。同一房间同时只能有一个 `staff` 或 `audit`，另一个报 `room_busy`。清单的键、上级默认值和首条消息的发件人见 teams.md。
- `audit <room> [--harness H --model M --effort E] [--to <地址>] [--out <目录>] [--contract <文件>] [--lang <语言>] [--wait [--timeout <秒>]] [--dry-run]`：一次审计。在 `<报告目录>/<UTC 时间>/` 写 `digest.json` 和 `digest.md`（同一秒的第二次审计用 `<时间>-2`，依此类推），再在秘书别名上新建一个会话（替换上一次的绑定，所以每次都是新上下文），角色 `secretary`，带秘书章程。任务只写五行：证据包路径、合约、上一份报告（这个房间自己的审计里最新一份 `report.md`，规则同 `digest` 的 `team.audits`；报告解析链接后须是房间某个 scope 或报告目录里的普通文件；和 `digest` 的 `team.previous_report` 由同一个函数选出，所以两边总是同一份；没有时写 none）、新报告的路径、报告语言（`--lang`，默认团队文件的 `lang`，再默认 English）。
  - 秘书别名：房间里恰好有一个角色为 `secretary` 的活跃成员时，就审计在它的别名上（有没有团队文件都一样）；多于一个报 `secretary_conflict`，什么都不做；一个都没有时用团队文件的秘书别名，再默认 `secretary`。
  - 报告目录和合约默认取团队文件，再默认房间第一个 scope 下的 `.team/reports`、`.team/CONTRACT.md`；合约文件不存在报 `contract_missing`，消息写明找的路径和它的来源，`--contract` 可改用别的文件。秘书型号默认取团队文件，没有时报 `invalid_argument`，要给 `--harness --model --effort`。
  - 替换时写明预期：被替换的成员必须仍是计划时那一个（成员 ID、原生 ID、角色 `secretary`）。建会话之前查一次，退掉旧绑定的同一个登记事务里再查一次；不符时报 `secretary_conflict`，什么都不退。若会话已经建出，错误写明它的 ID、它没有登记，让它留着（别名上现在的成员不动，也不会因此多出一个秘书）；错误里从不给针对这个别名、带 `--replace` 的认领命令。其他 spawn 在登记时发现别名已被另一个活跃成员占着（`member_changed`）时同样不给 `--replace`，给的是换一个新别名的 `join`。
  - 上级依次是：`--to`；团队文件的 `under`（已不是成员时跳过，结果的 `warnings` 写明）；运行 `audit` 的会话。团队文件里的短别名（这一版之前写下的）按团队自己的房间解析，不按调用者的房间。新秘书从不沿用旧秘书的上级；三者都没有时它没有上级：调用者有身份（只是没登记）时，`warnings` 说明这次审计的报告按汇报路由发给调用者（它发的任务），以后没有任务的汇报不发给任何人；调用者没有身份时说明它的汇报不发给任何人（只记下）。上级不能在被审计的团队里（房间成员及其全部下属，跨房间），否则报 `invalid_parent`；调用者是团队成员又没指定上级时也报 `invalid_parent`。写证据包期间上级变成了团队的一员时，spawn 之前再查一次，报 `invalid_parent`，什么都不建。
  - `--wait` 等本次新建的会话（不是别名），和 `spawn --wait` 一样有启动宽限：看到回合在跑之后、或宽限过去之后，空闲才算结束；在那之前不读草稿。秘书正常结束并写了 `report.md` 时打印结论和路径。报告和 `digest --file` 走同一个读取检查：解析链接后不是房间某个 scope 或报告目录里的普通文件时不读，当作没写，结果带 `"refused": "outside_team"` 并报 `report_missing`。结论从整份报告里取，不受 `digest --file` 打印的 40,000 字符所限；报告超过 4 MiB（4,194,304 字节）时不算报告，一个字也不读，结果带 `"refused": "too_large"` 并报 `report_unreadable`。结论：标题里带 Verdict 或「结论」、冒号后有文字时取冒号后的文字；否则取这一节里（下一个标题之前）第一行不是标题的文字；以这两个词开头的正文行取整行。找不到就没有结论，绝不取别的节的行。否则结果带 `errors` 并以 1 退出：`secretary_blocked`（停在审批或问题上）、`secretary_timeout`（到时还在跑，说明有没有草稿）、`secretary_unobserved`（无法观察到结束）、`report_missing`（结束了没写报告）、`report_unreadable`（报告太大）；这时不给结论。新秘书的原生 ID 写回团队文件里秘书的记录。
  - `--dry-run` 只读，打印任务、将要做的 spawn 和 `warnings`。同一房间同时只能有一个 `staff` 或 `audit`（`room_busy`）。何时审计由调用者自己安排。

## 状态、阅读与搜索

- `whoami [--live]`：自己的身份、队友卡片（带 `unread`）和本机其他房间。不在任何房间的会话得到自己的地址、未读数和本机的房间（JSON 的 `self` 为 `null`，地址在 `caller`），退出码 0；完全没有身份时才是 `missing_self`。调用者那一行带 `| charter <名称>`，JSON 的 `self.charter` 是章程名、路径或 `null`（来源同 `charter`）。
- `status [<地址>|@<room>] [--live]`：状态卡，含交接和末轮摘要。
- `resolve <地址>`：解析别名或原生 ID。
- `read <地址> [--outline|--compactions|--first N|--from INDEX [--count N]|--last N] [--pages K] [--budget-chars N]`：读主对话，默认最后 5 条。
  - 位置选项只能选一个；`--count` 只配 `--from`；`--outline` 可配 `--from`。提纲的序号就是 `--from` 的序号，每次压缩占一行。
  - 一页默认 5000 字符（256 到 64000），`--pages` 一次最多 20 页。被截断的页最后一行是 `Next: session-dns read …`，原样运行即可，在 `session-dns on <机器> --` 之后也一样；JSON 带 `next_command`。读到结尾时最后一行说明是历史的结尾还是所选范围的结尾。
  - Claude Code 会话跨压缩从第一条读起，压缩行的正文是摘要，`--compactions` 只列这些行。续页用 `--from`、`--offset`、`--snapshot`；记录变了报 `snapshot_changed`，从头再读。其他宿主的续页用 `--cursor`。
  - 工具调用和子代理在 `session-view` 里看（Codex、DSH、Kimi、AGY）。
- `search <地址>|@<room> '<查询>'`：搜索一个会话或全房间；`<机器>:<地址>` 在那台机器上搜。
- `digest <地址>|@<room> [--since <时间>] [--stale-after <时长>] [--no-git] [--no-live] [--out <文件>] [--file KIND [--at <时间>]]`：给审计用的确定性证据包，只读，不调用模型，不发信，不写登记库。`<地址>` 取该成员及其全部下属（跨房间）；`@<room>` 取房间成员及其下属（下属可在别的房间）。一次看清“哪些已证实、哪些只是声称、谁卡住、谁在等谁”，不必读记录。状态、证据和停滞的判断见 [投递语义](semantics.md) 的「证据包」。
  - 每个成员探测一次（同 `tree --live`），读一次会话记录元数据；每个工作目录跑几条本地 `git`（每条 5 秒超时，不走网络）。`--no-live` 不探测宿主状态（`state` 为 `not_probed`），记录元数据和 git 照读；`--no-git` 一条 git 都不跑（连找项目也不用 git，`project` 里的分支和仓库因此不明）。
  - `--since`：ISO 时间（不带时区按本地时间）或时长（`90s`、`30m`、`2h`、`1d`、`1h30m`）。窗口之前已结束的工作、汇报和签到不列；仍未结束的工作总是列出。提交按此时间之后列。
  - `--stale-after`：成员有未结束的工作、且自工作到达后沉默超过这个时长，算停滞；默认 `30m`，纯数字是秒。受阻的成员不论沉默多久都算停滞。
  - `--out <文件>`：另把包写到文件；扩展名 `.md` 或 `.txt` 写文本，其他写 JSON。屏幕照常输出。
  - 文本输出一屏：先摘要行（房间有团队文件时再加一行 `team:`），再「等待」「停滞」「无证据的汇报」，然后成员表、工作表、汇报表和警告；每节最多 8 行，其余看 `--json`。提交 ID 一律印 7 位；git 状态读不出时印 `status unknown`，绝不印 `clean`；分支已并入基准时印 `merged`。
  - JSON 顶层键固定：`schema_version`、`generated_at`、`host`、`target`、`target_kind`（`member`/`room`）、`since`、`stale_after_seconds`、`options`、`warnings[]`（`code`、`message`）、`counts`、`waiting[]`、`stalled[]`、`reports[]`、`members[]`、`work[]`、`truncated`（每个被截断的列表丢了几条）、`team`、`room_id`（房间目标时是房间的注册 ID，否则 `null`）。时间一律 UTC，形如 `2026-01-02T03:04:05Z`。
  - `members[]`：`ref`、`native`、`role`、`model`、`harness`、`room`、`parent`（上级已离开时另有 `parent_left`）、`depth`、`state`、`state_source`、`state_since`/`state_seconds`/`state_since_basis`、`blocked`、`last_activity{at,source,seconds}`（取记录最后活动、本成员最后一封发信、最后一次签到中最晚的，`source` 为 `transcript`/`mail`/`checkin`）、`last_transcript_activity`、`unread`、`open_work`、`shown`、`cwd`、`cwd_source`、`project`、`subagents{total,listed,running,unknown}`（`running` 数的是扫描到的全部子代理里正在运行的，不只是列出的那些；`unknown` 是列出的里面状态读不出的；宿主记录读不到时为 `null`）、`checkin{note,handoff,at,history[],history_total}`（历史最新在前，最多 10 条）和 `git`。`cwd` 是成员工作的文件夹，`git` 从它算起（汇报里相对路径的证据另有查找顺序，见 [投递语义](semantics.md) 的「证据包」），依次取：`spawn --worktree`（`staff` 的 `worktree: true` 也是）为这个会话建的 worktree，即章程副本记下的路径，目录还在时用（`cwd_source` 为 `worktree`）；会话自己的文件夹，即 harness 记下的开始文件夹，不知道时取最近所在的文件夹（`project.home`，再 `project.cwd`；`session`）；成员登记的 scope 中第一个在本机仍是文件夹的（`card`）；都不是本机的文件夹时 `cwd`、`cwd_source` 为 `null`。汇报里提到的文件所在的文件夹从不当作 `cwd`。`project` 与 `tree --live` 的相同。
  - `git`：`root`、`branch`、`detached`、`head`、`dirty`（已跟踪文件的改动数）、`untracked`（未跟踪条目数，新目录算一条）、`last_commit{sha,subject,time}`、`base{ref,source,fork_point,since_fork,ahead,behind,merged}`、`merged`（同 `base.merged`）、`upstream{ref,ahead,behind}`、`commits[]`（最多 10 条）、`commits_total`、`commits_basis`。分叉点先看 git 自己记下的分支创建（reflog 里的 `branch: Created from X`，`source: branch_created`），否则取与默认分支（`origin/HEAD`、`main`、`master`，`source: default_branch`）的合并基点。比较对象 `ref`：X 是分支名时就是 X；X 是提交 ID 或 `HEAD`（`spawn --worktree` 建的分支都是这样）时改用默认分支，所以 `ahead` 只数分支自己的提交，不把并进来的默认分支提交算进去。`since_fork`：分支建立以来分支上的提交数，包括从基准并进来的提交，所以它不等于成员自己的成果。`merged`：分支的最新提交已包含在基准（`ref`）里；它只说明分支没有基准之外的提交，不说明成员的工作已合入——只把基准的新提交快进进来、自己一行没提交的分支也是 `merged`。分叉点以来没有任何提交或没有 `ref` 时为 `null`。`commits_basis`：`since`（有 `--since` 时）、`fork_point`、`upstream`，都没有时为 `null` 且不列提交。不是仓库时为 `{"error": ...}`；不知道工作目录时为 `null`。
  - `work[]`：子树里的成员发出或收到的每个任务和问题：`id`、`from`、`to`、`kind`、`form`、`created`、`age_seconds`、`state`、`delivery`（原始投递状态）、`arrived`（是否已到达）、`answer_id`、`answered_via`、`answered_at`、`answer_kind`、`open`（仍欠着回音）、`replied`、`reply_id`（收信人对它的第一封 `reply`）、`first_line`（首个非空行，至多 160 字符）、`body_length`；spawn 的首条任务（幂等键是 `spawn-` 加 spawn 的预留令牌）带 `first_task`，`staff` 的待命便条不是工作，不列在这里，投递失败带 `reason`，收到过“等待批准”通知的带 `blocked_notice`，涉及别的机器的带 `other_machine`。截断时未结束的先保留，各自最新在前。
  - `reports[]`：子树成员发出的 done/failed 汇报，最新在前，最多 50 条：`id`、`from`、`to`、`at`、`age_seconds`、`outcome`、`reply_to`、`delivery`、`text`（汇报正文，不含交接，至多 1500 字符，截断时 `text_truncated`）、`handoff`、`evidence[]`、`evidence_found`（列出的证据里本机找到的条数）、`evidence_truncated`（超出 20 条没列出的条数）、`no_evidence`、`unverified`。
  - `waiting[]`：`waiter`、`on`、`kind`、`id`、`state`、`since`、`age_seconds`、`first_line`。未结束的工作（`open: true`，含只收到 `reply` 的任务和回合已结束却没汇报的任务）各一条；停在批准或提问上的成员一条，`on` 为 `input`，`kind` 为 `needs-input` 或 `queued-not-started`。未结束的在前，各自最老的在前；最多 100 条。
  - `stalled[]`：`ref`、`why`（`blocked` 或 `quiet`）、`state`、`quiet_seconds`、`last_activity`、`open`、`oldest_open{id,kind,from,age_seconds}`、`reason`（受阻的以 `blocked (…)` 开头）。受阻的在前；最多 100 条。
  - `counts`：`members`、`members_by_state`、`tasks{open,replied,done,failed,answered,settled,total}`（`replied`：仍未结束、但收到过回复的任务）、`work`（按 `task`/`question` 分别给每种状态的数目）、`reports{total,done,failed,with_evidence,no_evidence,unverified}`、`unread`、`waiting`、`stalled`。计数在截断之前算。
  - `team`：房间（成员目标时是该成员的房间）有团队文件（`staff` 写下）时为 `{"room", "file", "contract", "reports", "previous_report", "secretary", "lang", "under", "board", "log", "handoffs", "files", "audits"}`；没有团队文件时为 `null`。`contract`、`board`（看板）、`log`（决策日志）是 `{path, exists}`，路径就是 `staff` 在首条任务里告诉主管的那几个，取团队文件新建时记下的路径（这一版之前写下、没记路径的团队文件按房间第一个作用域下的 `.team/` 推出）；`handoffs` 是交接目录 `{path, exists}`，只列出，不能用 `--file` 读。`files` 是 `--file` 接受的种类。`reports` 是报告目录，`previous_report` 是这个房间自己的审计（见 `audits[]`）里最新一份 `report.md` 解析链接后是房间 scope 或报告目录里普通文件的，`audit` 选上一份报告用的是同一个函数。`audits[]` 只列这个房间自己的审计：报告目录下名字是 `audit` 起的时间形状（只认 ASCII 数字；`archive-²` 这类名字直接略过，不会出错）、本身是目录（不是链接）、里面的 `digest.json` 指向这个房间（记了房间注册 ID 时还要相同）的目录，其余一概不算，`--at` 也不接受，`audit` 选上一份报告也用这一条。新的在前，最多 10 条：`at`（审计目录名）、`path`、`exists`、`verdict`（按 `audit` 的同一规则从整份报告里取，报告不存在或没有结论时为 `null`；报告超过 4 MiB 时不读，为 `null` 并另有 `unreadable: "too_large"`）、`verified`（`{done, total}`，取自绑定这个报告路径的 `report --done '<结论> | verified X of N | <报告路径>'`，只认发信时是本房间秘书的成员发的那份；`X`、`N` 可以是任何十进制数字，如全角的 `２`，审计目录名只认 ASCII 数字是另一回事；没有这行或解析不了时为 `null`）。报告正文里别的东西都不解析。文本输出在 `team:` 行下再加一行最新审计的结论和核实数。
  - `--file KIND [--at TIMESTAMP]`：只打印房间的一个团队文件，不出证据包。`KIND` 为 `contract`、`board`、`log` 或 `report`（最新一份审计报告；`--at` 按 `audits[].at` 取别的）。只读团队记下的路径，`KIND` 不接受路径。`--json` 时为 `{kind, path, exists, at, modified, text, truncated}`，`text` 超过 40,000 字符截断并 `truncated: true`；不带 `--json` 只印正文。文件不存在时 `exists: false`、`text` 为空，退出码 0。记下的路径解析链接后不是房间某个 scope 或团队报告目录里的普通文件时不打开：`exists: false`、`"refused": "outside_team"`、`text` 为空，退出码 0（记在房间外的契约也一样）。`KIND` 不是 `report` 时不打开任何审计报告。不带 `--json` 时原样打印文件内容，不加换行；换行符也不转换（`\r\n` 照旧是 `\r\n`），`--json` 的 `text` 也一样；文件不存在时什么都不印。没有团队文件的房间报 `no_team`；未知种类、对非 `report` 用 `--at`、`--at` 找不到这次审计，报 `invalid_argument`。带 `--file` 时不探测成员，不跑 git，不能与 `--out` 同用。在别的机器上：`session-dns on MACHINE -- digest @ROOM --file report --json`。
  - 错误：`member_not_found`、`group_not_found`、`invalid_target`、`invalid_since`、`invalid_duration`；别的机器上的成员用 `session-dns on <机器> -- digest ...`。

## 范围核对

- `check-scope --path <路径> [<路径> ...] [--text <文本>]`：四种结果都以 0 退出，读 JSON 的 `verdict`，只有 `match` 时直接继续。

## 发送、新建与等待

- `send <地址> '<文本>'|--task <文本>|--task-file <文件>|-`：在回合边界排队。文本紧跟地址，写在其他选项之前（Python 3.9 不接受放在选项之后的文本）。
  - 目标支持改写队列（Codex）时：回执 `merged_into` 表示这条全文追加进了同一发件人更早的队列项；`notice.merged` 表示提示改写了已排着的提示；`notice.rewritten` 表示合并信件时排着的提示已改成最新内容。规则见 [投递语义](semantics.md)。
  - `--kind task|question|note`：任务（默认）、要答复的问题、只告知的便条。
  - `--form auto|inline|wake`：全文排队，或存信只送提示（默认自动选）；`--rewake` 在已有未读提示时再提示一次。
  - `--idempotency-key <键>`：重试不重复投递；以 `spawn-` 或 `staff-first:` 开头的键，以及恰好是 `spawn` 或 `staff-first` 的键（广播会在键后接 `:<收件人>`；都不分大小写），留给 spawn 和 `staff` 的首条消息，`send`、`ask`、`spawn`（含另一台机器上的 spawn）和其他机器代发的信都报 `reserved_key`。`--cross-group`：发往其他房间。
  - `--wait [--timeout <秒>] [--interval <秒>]`：等这一轮结束。`--notify`：对方停下却没回复时给自己留信。
- `send @<room> '<文本>'`、`send @<room>:<角色> '<文本>'`：给房间里除自己外的每个活跃成员（或只给角色为该角色的成员，不分大小写）各发一封。默认类型是 `note`（存信、不提示、不开回合）；要给每人一个任务或问题必须显式写 `--kind task` / `--kind question`，每封都会在对方开一个回合。
  - `--idempotency-key <键>` 对每个成员变成 `<键>:<harness>:<ID>`，同一次广播重跑不会重复投递。别的房间照常要 `--cross-group`。`--wait` 和 `--notify` 只接受单个收件人，广播时拒绝；广播后用 `session-dns wait @<room>`。
  - 每个成员一条结果：文本每人一行（`room/alias | <回执>` 或 `room/alias | <代码>: <消息>`）加一行汇总；JSON 为 `{"broadcast", "room", "role", "kind", "sent", "results": [{"to", "native", "dispatch"} 或 {"to", "native", "error"}], "errors": [...]}`。收不下的成员（例如没有东西能唤醒的 Claude Code 会话收到任务）单独失败；有任何失败时退出码 1。房间里没有别的成员或没有该角色的成员时报 `no_recipients`。
- `ask <地址> '<问题>'|--task-file <文件>|- [--idempotency-key <键>] [--timeout <秒>] [--expect-native HARNESS:ID] [--cross-group]`：发一个问题，等这一轮结束，返回与这次投递绑定的回答。只对本机的其他会话（其他机器报 `unsupported_ask`，问自己报 `invalid_target`）；默认等 120 秒。
  - 回答取对方对这条消息的 `reply` 或 `report`；没有时取这条消息所开启回合的最后一条消息（`answer_source` 为 `reply`、`report` 或 `turn`）。对方不必运行任何命令，写不了信箱的会话也能回答。
  - `status`：`answered`；`settled-no-reply`（回合正常结束，没有回答）；`stalled`（还没结束：`turn-running`、`turn-end-missing`、`needs-input`、`queued-not-started`、`no-reply-yet`）；`failed`（`delivery-failed`、`reported-failed`、`turn-<状态>`、`target-gone`）；`unknown`（`unobserved`、`history-unreadable`、`question-not-in-recent-history`、`delivery-unconfirmed`：看不到状态、读不到记录，或宿主没有确认收下）。原因在 `reason_code`。回合没结束时已写出的文字放在 `partial_answer`，`answer` 保持为空。
  - 同一个键再次运行不重发，只再看一次：`stalled` 之后可以变成 `answered`。`retryable` 为真表示再看可能有新结果。换了正文或目标报 `idempotency_conflict`。`ask --dispatch <ID>` 不发送，只查看之前那次提问；只有提问者自己查看才会把问题记为已了结。
  - `--expect-native`：目标别名此刻绑定的不是这个会话就不发（`binding_mismatch`）。
  - 退出码：`0` answered，`3` settled-no-reply，`4` stalled，`5` failed，`6` unknown，`1` 没有发出，`2` 用法错误。JSON 带 `schema_version`、`dispatch_id`、`target`、`delivery_status`、`turn_id`、`turn_state`、`turn_status`、`observed`。
- `nudge <地址>`：给有未读信件的会话再送一次提示。
- `spawn <room>/<alias> [--harness codex|dsh|agy|claude] [--cwd <目录>] [--role <角色>] [--name <标题>] [--model <型号>] [--effort <档位>] [--scope <目录>] [--prompt <文本>|--task-file <文件>] [--no-preamble] [--parent <上级>] [--if-absent|--replace] [--cross-group] [--wait] [--notify|--no-notify]`：新建、登记并派首条任务。`<机器>:<room>/<alias>` 由那台机器创建，见“其他机器”。`--if-absent`：别名上已有成员且宿主、角色、范围、上级与所要的一致时直接沿用（JSON 的 `spawn` 为 `reused`，不发任何消息），不一致报 `spawn_conflict` 并列出 `differs`；没有成员时照常新建（`created`）。`--cwd` 须在房间范围内。Codex 默认标题是 `<room>/<alias> · <角色>`；旧版 `codex-bridge` 拒绝 `--name` 时用它的默认标题。
- `spawn ... --front herdr [--herdr-session <名称>] [--herdr-workspace <标签>]`：不建无界面会话，而在新的 Herdr 窗格里启动该 harness 的交互 CLI，人可以看着并接手。支持 `--harness claude` 和 `--harness codex`：Claude Code 由 session-dns 用 `--session-id` 预先定下会话 ID；Codex 先由 Codex CLI 的一个临时 App Server 建好线程（带 `--cwd`、`--model`、`--effort`、`--name`，建完即停，托管 daemon 不持有它），再在窗格里 `codex resume <ID> --no-daemon [-m] [-c model_reasoning_effort=]` 续上（建线程失败报 `front_failed`，不开窗格）。agy 无法预定 ID，Herdr 也不能可靠地报出新会话的 ID，报 `unsupported_front`，什么都不创建。窗格放在以房间名为标签的工作区（没有时新建）里、以别名为标签的标签页中，全部 `--no-focus`，不动人的当前焦点和布局。Herdr 会话默认是调用者所在的会话（`HERDR_SESSION`），否则是 Herdr 的默认会话；会话没有运行、`herdr` 不在 PATH 或 `SESSION_DNS_HOSTS` 不含 `herdr` 时报 `front_unavailable`。`--model`、`--effort`、`--name`（默认 `<room>/<alias>`）照常传给 CLI，`--cwd` 是窗格的目录。启动时停在提示（例如文件夹信任）报 `front_not_ready`，`pane_id` 指出窗格，session-dns 不替人回答，也不登记成员。成功后窗格记为成员的 Herdr 位置（`tree` 的 `shown`），首条任务和之后的信件照 Herdr 会话的规则存信并在空闲时键入提示；Claude Code 的首条提示等到 Herdr 报出会话 ID（SessionStart hook 跑完）后才键入；Codex 的 hook 在第一个回合开始时才跑，所以 Codex 的首条提示不等，键入后再查一次。session-dns 不对这类会话运行 `claude -p --resume`；Codex 线程只要它的窗格（spawn 记下的位置）还显示它，信件就只存信加提示，不经 daemon 开回合，窗格关掉后才回到普通 Codex 线程的投递。结果的 `front` 给出 `session`、`pane_id`、`tab_id`、Herdr agent 名和 `session_reported`（Herdr 是否已报出该会话 ID）。
- `spawn <room>/<alias> ... --worktree [<路径>] [--base <提交>]`：让新成员在自己的 git worktree 里工作，分支为 `<room>/<alias>`。`--cwd`（默认房间或成员的第一个 scope）必须在一个 git 工作树里，否则报 `not_a_repository`。默认路径是仓库主工作树的同级目录 `<仓库>.worktrees/<room>-<alias>`（从某个 worktree 里 spawn 也放在主工作树旁边）；环境变量 `SESSION_DNS_WORKTREE_ROOT` 换掉上一级目录（`$SESSION_DNS_WORKTREE_ROOT/<room>-<alias>`）；给了路径就用该路径。新分支从 `--base` 开始，默认是 `--cwd` 所在仓库的 `HEAD`；`--base` 不是提交时报 `invalid_base`；不带 `--worktree` 给 `--base` 是用法错误。会话的目录是 `--cwd` 在仓库里的同一个子目录（worktree 里没有这个子目录时用 worktree 根目录），`--scope` 里落在仓库内的路径也一并换到 worktree 里。worktree 不在房间范围内时把它的根目录加进房间的 scope，`check-scope` 在那里照常匹配。路径写成 `--worktree=<路径>`，或把 `<room>/<alias>` 放在 `--worktree` 前面，免得地址被当成路径。
  - 可重复：路径上已有本仓库在这个分支上的 worktree 时直接沿用（`created: false`）。沿用前核对该目录确实是这个仓库在这个分支上的检出；git 仍登记着、目录却已移走或换成别的目录时报 `worktree_conflict`，提示先 `git -C <仓库> worktree prune`。分支存在而没有 worktree 时把它检出到该路径（`created: true`，保留分支上已有的提交）；路径存在但是别的东西（非空目录、文件、其他分支的 worktree），或这个分支已检出在别处，报 `worktree_conflict`，什么都不建、预留释放。
  - 会话的目录（`--cwd` 在 worktree 里的对应位置）解析链接后必须仍在 worktree 内，否则报 `invalid_cwd`，并照下条收回本次建的东西。
  - 会话没建成（harness 报错且确定什么都没启动）时，在别名预留仍然持有期间收回本次建的东西，然后才释放预留：只删除本次 `git worktree add` 自己完成的部分——它在自己新建、且仍是空的目录里建的 worktree，以及这次调用之前不存在、由这次 add 建出的分支（`git update-ref -d` 带旧值核对）。别的一律保留并在错误里列出：`worktree_kept`、`branch_kept`；路径已登记、或分支提交与起点相同，都不足以说明是本次建的。`git worktree add` 中途失败或超时报 `worktree_failed`，错误写明它留下的 worktree 和分支。错误带着窗格或原生 ID（例如 `agent_not_ready`，或 Codex 线程已建出而 Herdr 窗格失败；Herdr 前端会把宿主的启动回执 `native`、`receipt`、`unconfirmed` 原样带出）时，会话可能还会起来：worktree 和分支保留并列出，保留的 worktree 先加进房间的 scope，错误里打印认领它的命令（也在 `details.claim` 里）：预留还在时先 `spawn-cancel`，再按 spawn 本来的登记方式 `join`，带角色、型号、映射进 worktree 的 scope、上级（需要时加 `--cross-group`），spawn 带了 `--replace` 时也带上。两个 spawn 解析到同一路径时（例如共用一个仓库的 `a/b-c` 和 `a-b/c`），在注册库旁的锁上排队，后一个报 `worktree_conflict`。
  - 登记失败（例如路由锁超时）时会话已存在：房间 scope 在登记之前已单独扩展、章程副本在会话建成时已记下，所以错误里打印的 `join` 命令照原样运行即可认领，`--scope` 可用，`charter` 读得出原章程。
  - `--if-absent` 与 `--worktree --scope` 一起用时，按映射到 worktree 之后的 scope 比较，同样的命令再跑一次得到 `reused`。
  - 结果 JSON 多一个 `"worktree": {"path", "branch", "base", "created"}`，新建分支时另有 `base_commit`（起点提交）。文本输出多一行 `Worktree <路径> | branch <分支> | created from <base>`（或 `reused`）。
- `spawn ... --charter <名称>|none`、`--charter-file <文件>`（二选一）：新成员的章程，见 [投递语义](semantics.md) 的「角色章程」。默认：`--role` 正好是内置章程名（`worker`、`principal`、`secretary`、`reviewer`）时用那份；`--charter none` 不给；角色没有内置章程时与以前一样。名称不存在报 `charter_not_found`，文件读不了、为空、不是 UTF-8 或超过 64 KiB 报 `charter_unreadable`，两者都在创建任何东西之前。结果 JSON 多一个 `"charter"`：内置名称、文件的绝对路径，或 `null`；文本输出多一行 `Charter <名称> (session-dns charter <room>/<alias>)`。`--if-absent` 沿用已有成员时也给出它的章程名。
- 登记步骤和其他改成员关系的命令要等正在进行的投递，见 [投递语义](semantics.md) 的「投递进行中改成员关系」。`spawn` 建出会话却登记失败时报 `spawn_registration_failed`，`details.claim` 给出认领它的确切命令。
- `spawn-cancel <room>/<alias> --token <令牌>`：释放中断的 spawn 留下的预留，令牌见 `group show`。
- `wait <地址> [...] | @<room> [--all|--any] [--timeout <秒>] [--interval <秒>]`：等一个或多个会话这一轮结束。卡片的 `"observed": false` 表示从未看到它运行，`blocked` 表示停在审批或问题上。
- `mark-read <地址> [...] | @<room>`：session-dns 开启的未读回合都已完成时把 Codex 线程标为已读。每个目标一行：`marked`、`read`、`unsupported` 或 `kept` 加原因；`kept` 也以 0 退出。
- `dispatches [--limit N]`：最近的投递回执。

## 信箱、汇报与树

- `check [--peek]`：读新信并标为已读；每封信末尾有回复命令。
- `check --brief`：未读信件每封一行，最老的在前，不标记已读：`<ID> | <类型> | from <room/alias> | <多久>前 | <长度> chars | <首行，至多 100 字符>`。JSON 为 `{"self", "brief": true, "messages": [{"id", "kind", "from", "from_ref", "from_native", "created_at", "age_seconds", "first_line", "body_length", "reply_to", "room"}]}`，不含正文。
- `check --id <ID> [--peek]`：只读这一封全文，只标记它已读（`--peek` 不标）。JSON 为 `{"self", "opened": <ID>, "messages": [<整封信>], "unread": <剩余未读数>}`；发给别的会话的信报 `not_addressee`。提示行只在它提到的信都读完后才撤回。管理者的做法：`check --brief`，挑值得读的 `check --id`，按需 `reply` 或 `report`；普通 `check` 读完（并标记）剩下的。
- `inbox [--sent] [--all] [--limit N]`：列信件，不改已读状态。
- `reply <ID> '<文本>'|--task-file <文件>|- [--notify|--no-notify]`：回复原发件人，不需要 `--cross-group`。回答自己拉起的会话的问题或汇报时默认 `--notify`。
- `report --done|--failed '<摘要>' [--handoff '<交接>'] [--to <地址>|parent]`：签到并通知交给自己工作的会话。`--to parent` 发给调用者的上级（别名正好叫 `parent` 的成员用 `--to <room>/parent`）。`--to` 点名的正是某项未结束任务的默认收件人（它的发件人；spawn 的首条任务则是上级）时，汇报绑定并结束最新的那一项；否则不结束任何任务。不带 `--to` 时收件人的顺序见 [投递语义](semantics.md) 的「谁收到汇报」；谁都没有时汇报照样记下、以 0 退出，并说明怎样用 `--to` 发出。签到卡片（`Done: …`/`Failed: …` 和交接）总会更新，`tree`、`status`、`wait` 显示它。汇报送达或记下时退出码 0，投递失败时 1。
- `tree [<地址>|@<room>] [--live] [--all] [--subagents] [--watch [<秒>]]`：按上下级显示活跃成员、所在前端（`shown`）和未读数；`--watch` 每 3 秒重绘，Ctrl-C 结束。不给地址时，一周内没有成员变动也没有收发消息的房间不显示，只在末尾列出名字和最后活动日期（JSON 里是 `quiet`）；`--all` 全部显示，给了地址或 `@<room>` 时不受影响。做完的房间用 `group archive <名称>` 结束。
  - JSON 顶层带 `schema_version`、`host`、`generated_at`。每个本机节点带 `id`、`host`、`parent`（上级在别的房间时也给出）、`in_flight` 和 `last_report`（最近一次 `report` 的 `id`、`kind`、`at`、是否带交接），不含任何正文。
  - `in_flight`：最近 24 小时内已到达（到达的意思见 [投递语义](semantics.md) 的证据包一节）、还没结束的任务和问题，最多 5 条，新的在前。任务只由绑定它、且已到达的汇报（`reply_to`）结束，汇报被拒收不算；没有发信人也没有上级的任务留到它的回合结束；回复不结束任务，条目带 `replied: true` 和 `reply_id`。问题由回复或绑定它的汇报结束。停止通知、`ask` 结论、承载或读到它的回合结束也会把它移出；“等待批准”的通知不会。每条有 `dispatch_id`、`idempotency_key`、`kind`、`from`、`stage`（`queued`、`stored`、`read`）、`queue_id`、`turn_id`、`age_seconds`、`replied`、`reply_id`。会话空闲却还有条目，说明那条消息没有得到回答。
  - `--live` 另给每个本机节点 `project` 和 `open`。`project` 是 `{"cwd", "branch", "repo", "worktree", "home", "home_repo"}`，不知道文件夹时为 `null`。`cwd`、`branch` 是会话最近所在的文件夹和它的 git 分支；`repo`、`home_repo` 是仓库主工作树的文件夹名（由 `git rev-parse --git-common-dir` 求得），同一仓库的各个 worktree 显示同一个 `repo`；`worktree` 为 `true` 表示 `cwd` 在一个链接的 worktree 里，`false` 表示在主工作树里，git 答不出时为 `null`。文件夹取自会话记录、Claude 桌面 App 的会话记录或 `spawn` 记下的 `--cwd`。`home` 是会话开始时的文件夹，会话之后换到别的目录也不变，`home_repo` 是它所在仓库的名字（不在仓库里为 `null`），按项目分组时用 `home_repo`：session-dns 新建的会话取 `spawn` 记下的 `--cwd`；Claude Code 取桌面 App 会话记录的 `cwd`，没有时取转录前 64 KiB 里第一条记录的 `cwd`；Codex 取 rollout 首行 `session_meta` 的 `cwd`；其他情况，以及开始文件夹无从得知时，`home`、`home_repo` 等于 `cwd`、`repo`。分支和仓库名对每个文件夹只运行一次本地 `git rev-parse`（2 秒超时，失败为 `null`），不联网。`open` 是 `{"kind", "app", "url", "reason"}`，只说明怎样把会话带到眼前，不执行：`url`（Claude 桌面 App 的 `claude://claude.ai/epitaxy/local_<ID>`；Codex Desktop 的 `codex://threads/<ID>`，`app` 为 `Codex`，虽然安装的应用包名为 ChatGPT）、`herdr`（Herdr 窗格显示该会话）、`terminal`（别的前端终端显示，session-dns 无法聚焦）、`none`（`reason` 说明原因：在终端里的 CLI、由 session-dns 在后台运行、`codex exec` 线程、agy 和 DSH 没有指向单个会话的链接、应用信箱）。`source` 是报告状态的适配器，不是显示会话的应用。
  - `--subagents`：每个本机成员行另带 `subagents`，从宿主自己的记录只读取出该会话拉起的子代理，以及子代理再拉起的子代理（最多向下 8 层）。每条有 `id`、`name`、`type`、`model`、`state`（`running`、`done`、`unknown`）、`started_at`、`last_active`、`summary`（最后一段文字，单行，至多 200 字符）、`depth`（成员直接拉起的为 1，它再拉起的为 2，依此类推）和 `parent`（拉起它的子代理的 `id`；`depth` 为 1 时为 `null`）。列表按树的顺序排：每个子代理后面紧跟它拉起的子代理，同级按各自子树里最近的活动排序。每个成员最多列 20 个，子代理只和它的上级一起列出；列不下时另给 `subagents_total`（总数）和 `subagents_truncated`（没列出的个数），正在运行的子代理和它们的上级先列；`subagents_running` 是扫描到的全部子代理里正在运行的个数，不只是列出的那些。目前读 Claude Code、Codex 和 agy；读不到记录的宿主（DSH、远程成员，或本机没有 agy 摘要库）不带这个键（不是空列表）。agy 的记录里没有型号和开始时间，这两项为 `null`。子代理不是成员，不能登记，也收不到消息。文本输出在成员下一行一个，以 `~ subagent` 开头，按 `depth` 逐级多缩进两格；上级没有列出的行末尾注明 `under <parent>`。
  - `--live` 另给 `state`、`source`（状态由谁报告）、`last_active`（会话记录里最后一条的时间）和 `blocked`。`blocked` 只在能证实时出现：`needs-input`（停在审批或提问上），或 `queued-not-started`（Codex：消息已被接受 1 分钟到 1 小时，会话不在运行，从发出到现在的回合都读过且没有一个带着它），附 `evidence` 和 `observed_at`。查不清时不报。不是 session-dns 新建的 Claude Code 会话（桌面 App、终端或 Herdr 窗格里打开的）由打开它的 Claude Code 进程报告：`busy` 为 `live:running`，`idle` 为 `live:idle`，等人回答或审批为 `live:blocked`（`blocked` 为 `needs-input`），`source` 为 `claude-code.process`；没有进程开着它时退回会话记录的时间。适配器说不出、而 Herdr 窗格显示该会话时取窗格的状态，`source` 为 `herdr`。这些状态只供显示，`wait` 和监督进程不据此判断回合结束。`status --live` 和 `whoami --live` 的卡片同样取进程报告。
- `open <地址> [--print]`：把会话带到眼前，做法同 `tree --live` 的 `open`：`url` 在 macOS 上运行 `open -b <应用包标识> <链接>`（按包标识，以免别的应用抢同一个链接前缀；其他系统报 `open_unsupported`，自己在应用里打开链接），`herdr` 运行 `herdr [--session S] agent focus <窗格>`。`--print` 只给出会运行的命令（`argv`），不执行。JSON 带 `ref`、`native`、`project`、`open`、`argv`、`performed`。`none` 或 `terminal` 报 `open_unsupported`（`message` 是原因），命令失败报 `open_failed`，退出码 1。
- `hook claude-stop`：Claude Code 的 Stop hook。从 stdin 读 hook JSON，以其中的 `session_id` 为收件人；有还没提示过的信件时输出 `{"decision": "block", "reason": "<提示行>"}`；否则什么都不输出，回合结束，已读而没回答的任务和问题不再算在途；从不让回合失败。安装（`settings.json` 的 `"hooks"` 下）：

  ```json
  "Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]
  ```

## 其他机器（经 ssh）

- `machine add <名称> --ssh <ssh 目的地> [--command <对方的 session-dns>]`、`machine list`、`machine remove <名称>`、`machine check <名称>`。
- `send <机器>:<地址> ...`：有身份时默认后台跟进回信（`--no-notify` 关闭），便条（`--kind note`）不跟进；不支持 `--wait`。`nudge`、`wait`、`mark-read` 只在本机。
- `spawn <机器>:<room>/<alias> --harness <h> (--prompt <文本>|--task-file <文件>) [--role] [--cwd] [--model] [--effort] [--name] [--scope] [--front herdr [--herdr-session <名称>] [--herdr-workspace <标签>]] [--no-preamble] [--if-absent|--replace] [--idempotency-key <键>] [--notify|--no-notify]`：由那台机器的 session-dns 创建、登记会话并存首条任务，用它自己的注册库、harness、Herdr 和规则（房间范围、`--cwd` 须在那里的范围内、信任提示）。必须给首条任务；新会话的 `reply` 和不带 `--to` 的 `report` 经发件箱回到本机调用者，跟进同远程 `send`。本机记一条 `form=remote` 的投递，结果给出 `<机器>:<room>/<alias>`、harness、原生 ID 和 `front`。不支持 `--wait` 和 `--parent`。那里拒绝时（别名已有、房间不存在、harness 不支持、`front_unavailable`）报那里的错误码，消息以机器名开头，本机不留投递；那里的 session-dns 太旧时报 `remote_spawn_unsupported`。`--worktree[=<路径>]`、`--base`、`--charter` 照样传过去（路径是那台机器上的路径，worktree 在那里建，结果里的 `worktree` 和 `charter` 来自那台机器）；带这几个选项时先问那里的 `version`，没有 `teams` 能力就报 `remote_spawn_unsupported`，什么都不建。`--charter-file` 指本机文件，远程 spawn 拒绝（`invalid_argument`）：把文件放到那台机器上，在那台机器上运行 `session-dns spawn ... --charter-file ...`（`on` 只运行只读命令，不能代为 spawn），或用内置名称。`staff` 不建别的机器上的成员：在那台机器上建房间，再从这里 `spawn <机器>:<room>/<alias>`。没收到回答时用同一个 `--idempotency-key` 重试，那里只建一次，返回已建的成员（`spawn` 为 `deduplicated`），连同第一次结果里的 `warnings`（例如那台机器没能保存章程副本），不论重放由本机直接回答还是再问那台机器。
- `sync [<机器> ...]`：取回其他机器留给本机会话的信件，然后照常 `check`。
- `on <机器> -- <命令> ...`：在那台机器上只读运行 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches`、`inbox`、`digest`（不接受 `--out`，在本机保存输出）或 `charter`。
- 对方回复你：`reply`，或 `report --to <本机主机名>:<harness>:<ID>`。`outbox --for-host <主机> [--ack ID] [--probe HARNESS:ID]` 和 `version` 供另一台机器调用。`version --json` 的 `features` 列出能力：`mailbox`、`front-end-hosts`、`remote-send`、`outbox`、`remote-spawn`、`teams`（`staff`、`audit`、`digest`、`charter`、`spawn --worktree/--base/--charter`、`send @<room>`、`check --brief/--id`）。

## 退出码与环境变量

- 退出码：`0` 成功；`1` 运行错误、投递状态为 `pending`、`unknown`、`failed`，或等待超时；`2` 用法错误。`ask` 另用 `3` 到 `6` 表示问题的结局，见上。`session-dns` 不带命令时列出日常命令并以 2 退出。
- `SESSION_DNS_DB`、`SESSION_DNS_HOST`：注册库路径（默认 `~/.local/share/session-dns/registry.sqlite3`）和主机名。
- `SESSION_DNS_SESSION_VIEW`、`SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE`、`SESSION_DNS_AGY`、`SESSION_DNS_HERDR`、`SESSION_DNS_ORCA`、`SESSION_DNS_SSH`：依赖命令的路径，未设置时从 PATH 找。
- `SESSION_DNS_CODEX_SOCKET`、`SESSION_DNS_DSH_SOCKET`：Codex App Server 和 DSH bridge 的 Unix socket。
- `SESSION_DNS_HOSTS`：逗号分隔的前端（`herdr`、`orca`、`claude-inbox`）；空值全部停用；未设置时启用已安装的 `herdr`、`orca`。
- `SESSION_DNS_MARK_READ=0`：不再把 Codex 线程标为已读。
- `SESSION_DNS_HELPER_INTERVAL`：后台进程的轮询间隔（秒），只能调小，供测试用。
- `SESSION_DNS_WORKTREE_ROOT`：`spawn --worktree` 默认路径的上一级目录。
- `SESSION_DNS_ROUTING_WAIT`：改成员关系的命令等正在进行的投递的秒数（默认 30，`0` 不等）。

## MCP 工具

宿主登记了 `session-dns mcp` 时，会话里有九个工具，名字通常带宿主加的前缀（例如 `mcp__session_dns__send`）。每次调用运行一条 `session-dns` 命令并返回它的输出，与命令行共用注册库，结果相同。

- `whoami`、`check`、`send`、`ask`、`reply`、`report`、`read`、`tree` 对应同名命令，参数名与命令行选项相同（`kind`、`wait`、`timeout`、`brief`、`id`、`last`、`live` 等）。消息正文放在 `text`，不需要引号或任务文件。
- `run` 运行其余任何命令：`argv` 是 `session-dns` 之后的词，命令在最前、选项在后，例如 `["spawn", "room/be", "--cwd", "/work/app", "--task-file", "-"]`，`stdin` 是 `-` 读到的内容。
- 调用者由宿主报告。结果里的地址不对时，在参数里加 `self`（`HARNESS:ID`）。
- DSH 里这组工具由 dsh-bridge 插件注册，名字是 `session_dns_whoami`、`session_dns_send`、`session_dns_run` 等，用法相同。
- 每次调用有时限（默认 55 秒）。`ask`、`wait` 和带 `wait` 的 `send` 到时返回“还没有回答”和一个 dispatch ID，之后用 `ask` 的 `dispatch` 参数或 `check` 再看，不要重发。
- 命令失败时结果标为错误，文本末尾有 `(exit N)`。
