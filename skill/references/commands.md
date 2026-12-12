# 命令速查与示例

所有子命令均以 `session-dns` 开头。全局选项 `--json`、`--self HARNESS:ID`、`--db FILE`、`--host HOST` 可放在子命令前后。

## 1. 房间与成员管理

```sh
# 创建房间并绑定目录（可多次传 --scope）
session-dns group create proj-x --scope /path/to/proj-x --description "项目 X"

# 查看房间成员与未释放的 spawn 预留
session-dns group show proj-x

# 列出活跃房间（含已归档加 --archived）
session-dns group list

# 更新范围或描述；归档房间（同时停用其成员）
session-dns group update proj-x --scope /path/to/proj-x --description "更新描述"
session-dns group archive proj-x

# 发现匹配当前目录的房间及未登记会话（纯只读，不修改数据库）
session-dns suggest --cwd /path/to/proj-x

# 同时发现未登记的子代理
session-dns suggest --cwd /path/to/proj-x --include-subagents
```

`suggest [QUERY] [--cwd DIR] [--include-subagents] [--timeout SECONDS]` 默认给所有 `session-view find` 调用合计 15 秒。可指定大于零且不超过 2,147,483 秒的预算，支持小数。自动发现先按目录查找，再用剩余时间搜索目录名。以 `--` 开头的目录名会被依赖当作选项，命令会跳过名称搜索并告警。显式同时传入查询和目录时，若旧版依赖拒绝目录参数，会尝试只按查询查找并告警，候选可能来自其它目录。

支持子代理过滤的 `session-view` 默认在宽泛查找中隐藏已识别的子代理。传 `--include-subagents` 时，每个发现阶段都会请求包含子代理。旧版依赖若拒绝该选项，会记录 `include_subagents_unsupported`，并在预算内沿用该版本的默认行为重试原查询和目录。按完整 ID 查找仍可以命中未登记的子代理，完整 ID 也可用于 `read`、`status` 和 `join`。

文本候选用 `[subagent]` 标记已识别的子代理。JSON 中候选的 `is_subagent` 可以为 `true`、`false` 或 `null`，`parent_session` 可以为 `HARNESS:ID` 或 `null`。依赖也可以省略这些字段。

依赖缺失、超时或返回无效数据时，命令仍以退出码 0 返回已匹配的房间和成功取得的候选。自动化读取 JSON 中的 `discovery_complete` 判断发现是否完整，读取 `warnings` 中的 `source`、`stage`、`code`、`message` 定位受影响的步骤。`truncated` 表示成功返回的页被截断，也会使 `discovery_complete` 为假。参数或注册库错误仍返回非零。

## 2. 登记、退出与签到

```sh
# 登记当前会话（自动读取 CODEX_THREAD_ID / DSH_SESSION_ID / ANTIGRAVITY_CONVERSATION_ID / CLAUDE_CODE_SESSION_ID）
session-dns join proj-x/lead self --role 架构协调

# 登记其它已有会话（支持可选窄范围 --scope、--replace 顶替别名、--move 迁移已有绑定）
session-dns join proj-x/qa dsh:session-<UUID> --role 测试与审查 --note "已就位"

# 里程碑签到（未传 --handoff 时会清空旧的 handoff 提示）
session-dns checkin "完成接口改造并跑通单测" --handoff "请 backend 核对迁移脚本"

# 退出当前绑定或指定别名
session-dns leave
session-dns leave proj-x/qa
```

## 3. 查看状态、读记录与搜索

```sh
# 查看自己身份、同组队友与本机其它房间
session-dns whoami
session-dns whoami --live

# 查看单个成员或整个房间的详细状态卡（含 handoff 与末轮摘要）
session-dns status @proj-x --live
session-dns status proj-x/backend --live
session-dns status "codex:$thread_id" --live

# 解析别名或原生 ID
session-dns resolve backend
session-dns resolve proj-x/backend

# 按别名读队友最近 N 条消息（默认 5 条；Codex、DSH、Kimi、AGY 委托给 session-view）
session-dns read proj-x/backend --last 5
session-dns read "dsh:$session_id" --last 5

# 了解一个会话的主要工作：先看提纲（每条消息一行：序号、时间、角色、字数、约 100 字的预览）
session-dns read proj-x/backend --outline
# 再读开头（原始请求通常在这里），或从提纲里的序号读起
session-dns read proj-x/backend --first 2
session-dns read proj-x/backend --from 40 --count 3
# 一次取多页（1 到 20，每页 --budget-chars 个字符，默认 5000）
session-dns read proj-x/backend --from 40 --pages 5
# 其他机器上的会话
session-dns read lab:proj-x/backend --outline
# Claude Code 会话跨压缩读取；只列压缩行（每行带摘要字数和预览），再用 --from 读某份摘要
session-dns read "claude:$session_id" --compactions
session-dns read "claude:$session_id" --from 16 --count 1

# 搜索单个成员或整个房间所有活跃成员
session-dns search proj-x/backend "migration"
session-dns search @proj-x "migration"

# Claude Code 会话由 session-dns 在进程内离线读取，只含用户与助手的文本
session-dns read "claude:$session_id" --last 5
```

`read` 的位置选项 `--first`、`--from`、`--last` 只能选一个；`--count` 只与 `--from` 合用；`--outline` 可加 `--from` 从某一行列起，不能与 `--first`、`--last`、`--count` 合用；冲突时报用法错误并说明该用哪个。提纲的序号就是 `--from` 接受的序号。上下文压缩在提纲里单独成行（`[compaction]`），占一个序号。Claude Code 会话从第一条消息读起，跨过每次压缩（沿压缩边界的 `logicalParentUuid`，文件里没有时接上边界之前最后写入的对话；边界之前没有记录时显示一行 `[earlier history not in this transcript]`），压缩行带摘要的字数和预览，`--from <该序号>` 读出摘要全文（角色为 `summary`），普通的 `--first`、`--from`、`--last` 读取中摘要也出现在原位；压缩后原样保留的消息只列一次；`search` 同样覆盖整个历史。`--compactions`（隐含 `--outline`）只列压缩行，可加 `--from` 从某一序号列起，只适用于 Claude Code 会话；session-view 只报告压缩的位置，从压缩行读起时从它后面的第一条消息开始。

一页默认最多 5000 个字符。页被截断时，文本最后一行是 `Next: session-dns read <引用> …`，JSON 带同样的 `next_command`（另有 `next`，即引用之后的参数），原样运行即得下一页，在 `session-dns on <机器> --` 之后也一样能运行；引用保持调用时写的形式。Claude Code 会话的续页是 `--from <序号> [--offset <字数>] [--count N] --snapshot <SHA256>`，`--snapshot` 与上一页不一致时报 `snapshot_changed`，应从第一页重新读取；`--offset`、`--snapshot` 只适用于 Claude Code。Codex、DSH、Kimi、AGY 会话的续页是 `--cursor <令牌> [--count N]`，令牌来自 session-view。`--pages K` 在一次调用里返回最多 K 个连续页，页之间有 `--- page N ---` 分隔，末尾是最后一页的 `Next:` 行。读到结尾时最后一行说明是历史的结尾（`End of history: nothing follows.`），还是所选范围的结尾及之后从哪里接着读。JSON 保留原有键，另有 `pages`（每页的消息或提纲行）、`truncated`、`end`（`history` 或 `selection`）、`ref`，提纲读取另有 `outline` 行（`index`、`timestamp`、`role`、`kind`、`chars`、`preview`）。`<机器>:<引用>` 在那台机器上读取（经 ssh，与 `on` 相同的只读路径），`Next:` 行保留机器前缀；`search <机器>:<引用> 查询` 同样可用。只看主对话文本；工具调用和子代理请用 `session-view`（Codex、DSH、Kimi、AGY）。

## 4. 防发错对话检查

```sh
# 优先传明确路径（可传多个路径，也可与 --text 合用）
session-dns check-scope --path /path/to/file.py --json
session-dns check-scope --text "帮我改一下 waystone 的配置" --json
```

`check-scope` 判定成功时四种 verdict 的退出码均为 `0`；自动化脚本应读取 `--json` 中的 `verdict` 字段，仅在 `match` 时直接继续。

## 5. 新建会话、排队派活与对账

```sh
# 在房间内拉起新 Codex、DSH 或 AGY 会话并自动登记（默认 --harness codex，附带房间身份前言，可用 --no-preamble 关闭；加 --wait 等待本轮结束）
session-dns spawn proj-x/backend --cwd /path/to/proj-x --role 后端实现 \
  --model gpt-6.3-astra --effort high --task-file task.md
session-dns spawn proj-x/qa --harness dsh --cwd /path/to/proj-x --role 测试与审查 \
  --name "项目 X 验收" --task-file qa-task.md --wait --timeout 1800

# 队尾排队发送消息（支持位置文本、--task、stdin `-` 或 --task-file）
session-dns send proj-x/backend --task-file task.md --idempotency-key proj-x-step1
session-dns send proj-x/backend - --idempotency-key proj-x-step2 --wait <<'EOF'
请补充回归测试并 checkin 结果。
EOF
session-dns send "codex://threads/$thread_id" --task '请汇总结果' --idempotency-key summary-step1
session-dns send "dsh:$session_id" --task-file task.md --wait --timeout 1800 --interval 5

# 等待一个或多个队友，或房间内除自己外的所有活跃队友结束当前轮次（返回最新状态卡、checkin 与末轮摘要）
session-dns wait proj-x/backend proj-x/qa --all --timeout 1800
session-dns wait @proj-x --any --interval 5
session-dns wait "codex:$thread_id" "dsh:$session_id" --all

# session-dns 开启的未读回合都已完成时把 Codex 线程标为已读（marked、read、unsupported 或 kept 加原因；kept 也以 0 退出，SESSION_DNS_MARK_READ=0 关闭）
session-dns mark-read proj-x/backend @proj-x

# 查看最近投递回执（可用 --limit 限制条数）
session-dns dispatches --limit 10

# 若 spawn 在外部创建后崩溃导致别名预留残留，先核对原生线程再释放预留
session-dns spawn-cancel proj-x/backend --token <token-from-group-show>
```

## 6. 信箱、汇报与派生关系

```sh
# 正文存入信箱，只向目标排队一行提示（默认 --form auto：长消息或对方有未读信件时自动如此）
session-dns send proj-x/backend --task-file long-plan.md --form wake
session-dns send proj-x/backend --kind question --task '迁移脚本放在哪个目录？'

# 提示已送达但对方仍未读时不会重复提示；需要时强制提示或补发
session-dns send proj-x/backend --task '补充说明' --rewake
session-dns nudge proj-x/backend

# Claude Code Stop hook（从 stdin 读 hook JSON，从不让回合失败；其他事件名静默退出）
# settings.json 的 "hooks" 下："Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]
session-dns hook claude-stop

# 收件人读取并标记已读（--peek 只看），按附带命令回复原发件人
session-dns check
session-dns check --peek --json
session-dns reply <ID> '在 scripts/migrate/ 下'
session-dns reply <ID> --task-file answer.md
# 回答自己拉起的会话的问题或汇报时默认 --notify：它停下却未汇报时收到 settled 信件
session-dns reply <ID> '先跑测试' --no-notify

# 列出收件或发件，不改变已读状态（--all 含已读的 wake 信件）
session-dns inbox --limit 10
session-dns inbox --sent

# 完工后通知最新一条任务或问题的发件人（拉起后没有别人派活时就是拉起者）；都没有时用 --to
session-dns report --done '接口改造完成，单测通过' --handoff '请 qa 跑回归'
session-dns report --failed '缺少数据库权限' --to proj-x/lead

# 按拉起关系查看活动成员
session-dns tree
session-dns tree @proj-x --live
session-dns tree proj-x/backend
session-dns tree --watch          # 每 3 秒重绘，Ctrl-C 结束；可加 --live 或 --watch 10

# 只告知近况、不需要对方处理：便条不提示，对方下次 check 时读到
session-dns send proj-x/backend --kind note '主干已合并，可以 rebase'

# 目标停下却未汇报时，给自己留一封 settled 信件（spawn 在有身份时默认开启，--no-notify 关闭）
# 回执的 watch 带 status 和 log；文本输出本机目标显示 supervisor: started，其他机器的目标显示 follower: started|running
session-dns send proj-x/backend --task-file task.md --notify
session-dns spawn proj-x/qa --role 测试 --task-file qa.md --no-notify
```

## 6a. 其他机器（经 ssh）

```sh
# 登记并检查另一台机器（DEST 是 ssh 目的地，例如 ~/.ssh/config 里的 Host 别名）
session-dns machine add lab --ssh lab-box [--command '~/bin/session-dns']
session-dns machine check lab
session-dns machine list

# 发给那台机器上的会话；有身份时默认后台跟进，每 15 秒拉取回信（--no-notify 关闭）
session-dns send lab:proj-x/backend --task-file task.md --idempotency-key lab-task-1
session-dns send lab:codex:<UUID> --kind question --task '测试机上的数据在哪里？'

# 手动取回其他机器留给本机会话的信件（回复、汇报），不带参数时问所有登记的机器，导入后照常 check
session-dns sync
session-dns sync lab

# 只读查看那台机器
session-dns on lab -- tree
session-dns on lab -- read proj-x/backend --last 3
```

对方收到的信件 `from` 为 `机器名:别名`（对方登记了本机时）或 `本机主机名:harness:原生ID`。对方回复或用 `report --done '<摘要>' --to <本机主机名>:<harness>:<原生ID>` 汇报时，信件存在对方的发件箱里，等本机 `sync` 或跟进进程取回。本机回复取回的信件时自动经 ssh 送回。ssh 未能运行命令时回执为 `failed`，命令开始后超时为 `unknown`，用同一 `--idempotency-key` 重试不会重复投递。远程目标不支持 `--wait`、`spawn`；`nudge` 和 `wait` 对远程目标报 `remote_ref`：`… is not available for a session on another machine`；`on` 只允许 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches`、`inbox`；读和搜索也可直接写 `read <机器>:<引用>`、`search <机器>:<引用> 查询`。

`check` 的每条信件包含 `id`（另有同值的 `dispatch_id`）、`kind`、`from`、`created_at`、`body`、`reply_to` 和回复命令，文本输出可直接阅读。`from` 为活动成员的别名引用，其次为原生引用，匿名终端为空。`whoami` 与 `status` 的卡片带 `unread`，即未读 `wake` 信件数。`--form inline` 发给不能排队的目标报 `unsupported_send`；`--form wake` 发给它时状态为 `stored`。`auto` 遇到这种目标时，若已启用的宿主（Herdr、Orca，或写明后的 Claude Code 收件箱）能定位它就经宿主送达提示；否则 `task` 报 `unsupported_send`，`question` 留信。`note` 总是留信且不提示，`--kind note --form inline` 报 `invalid_form`。前端都回答忙时回执为 `stored`，`notice.deferred` 为真，`notice.waker` 给出后台唤醒进程的日志路径。`tree` 的节点带 `shown`（如 `herdr w1:p2`），文本输出末行提示 `session-dns read <ref> --outline`，再用 `--first N` 或 `--from INDEX` 读。

Codex 默认使用 `房间/别名 · 角色` 作为会话标题，省略角色时使用 `房间/别名`。`--name` 可指定 Codex 或 DSH 的标题，AGY 只把它写进建会话的首条消息。DSH 省略该选项时沿用宿主默认标题。如果旧版 `codex-bridge` 在解析参数时明确拒绝 `--name`，会退回到该版本的默认标题。

完整 UUID 接受 `codex:<UUID>` 和 `codex://threads/<UUID>`。DSH 的 `dsh:<ID>` 可带或省略 `session-`。Claude Code 只接受完整的 `claude:<UUID>`。一次性联系未登记的会话可直接使用这些原生引用。已有房间成员仍按其当前登记确定路由和跨组校验。查阅和等待也可用原生引用。

## 7. 退出码与环境变量

- **退出码**：`0` 成功（含 `check-scope` 完成判定）；`1` 业务/运行错误或投递状态为 `pending`/`unknown`/`failed`；`2` 参数用法错误。
- **常用环境变量**：
  - `SESSION_DNS_DB`：覆盖默认注册库路径（默认 `~/.local/share/session-dns/registry.sqlite3`）。
  - `SESSION_DNS_HOST`：覆盖主机名。
  - `SESSION_DNS_SESSION_VIEW` / `SESSION_DNS_CODEX_BRIDGE` / `SESSION_DNS_CODEX_SOCKET` / `SESSION_DNS_DSH_BRIDGE` / `SESSION_DNS_DSH_SOCKET` / `SESSION_DNS_AGY`：覆盖依赖命令或本机 bridge Unix socket 路径。
  - `SESSION_DNS_HOSTS`：逗号分隔的宿主名（`claude-inbox`、`herdr`、`orca`），空值停用；未设置时启用已安装的 `herdr`、`orca`。`claude-inbox` 默认关闭：Claude Code 会把这类消息扣下等用户批准，除非接收会话的 `crossSessionInbound` 设置接受，这由用户决定；写明后才启用，`queued` 只表示已写入 socket。
  - `SESSION_DNS_SSH`：到其他机器所用的 ssh 可执行文件，未设置时从 PATH 查找。
  - `SESSION_DNS_HELPER_INTERVAL`：后台监督、唤醒和跟进进程的轮询间隔（秒），只能比默认值小，供测试使用。
  - `SESSION_DNS_HERDR` / `SESSION_DNS_ORCA`：前端可执行文件，未设置时从 PATH 查找。
