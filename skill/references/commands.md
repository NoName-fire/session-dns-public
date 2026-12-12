# 命令参考

每条命令以 `session-dns` 开头。`--json`、`--self HARNESS:ID`、`--db FILE`、`--host HOST` 可放在命令前后。每条命令的 `--help` 列出全部参数，日常的八条（`send`、`check`、`reply`、`spawn`、`report`、`wait`、`read`、`whoami`）还附有例子。

地址：`<room>/<alias>`、所在房间里的裸别名、原生 ID（`codex:<UUID>` 或 `codex://threads/<UUID>`，`dsh:<ID>` 带不带 `session-` 都行，`agy:<UUID>`，`kimi:<ID>`，完整的 `claude:<UUID>`），其他机器上的 `<机器>:<地址>`。`@<room>` 表示房间里除自己外的活跃成员。未登记的会话可直接用原生 ID；已登记的仍按登记关系路由和校验。

## 房间与成员

- `group create <room> --scope <目录> [--scope ...] [--description <文本>]`：建房间。
- `group update <room> [--scope ...] [--description ...]`、`group show <room>`（成员和未释放的 spawn 预留）、`group list [--archived]`、`group archive <room>`（同时停用成员）。
- `suggest [<查询>] [--cwd <目录>] [--include-subagents] [--timeout <秒>]`：只读发现匹配的房间和未登记会话。所有查找合计默认 15 秒，先按目录再按目录名。依赖缺失、超时或出错时仍以 0 返回已得到的结果；JSON 的 `discovery_complete`、`warnings`（`source`、`stage`、`code`、`message`）和 `truncated` 说明缺了什么。子代理默认隐藏（`--include-subagents` 包含），文本以 `[subagent]` 标记，JSON 有 `is_subagent` 和 `parent_session`。按完整 ID 查找总能命中。
- `join <room>/<alias> [self|HARNESS:ID] [--role <角色>] [--scope <目录>] [--note <文本>] [--replace] [--move]`：登记。`self` 从 `CODEX_THREAD_ID`、`DSH_SESSION_ID`、`ANTIGRAVITY_CONVERSATION_ID` 或 `CLAUDE_CODE_SESSION_ID` 识别自己。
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
  - `--kind task|question|note`：任务（默认）、要答复的问题、只告知的便条。
  - `--form auto|inline|wake`：全文排队，或存信只送提示（默认自动选）；`--rewake` 在已有未读提示时再提示一次。
  - `--idempotency-key <键>`：重试不重复投递。`--cross-group`：发往其他房间。
  - `--wait [--timeout <秒>] [--interval <秒>]`：等这一轮结束。`--notify`：对方停下却没回复时给自己留信。
- `nudge <地址>`：给有未读信件的会话再送一次提示。
- `spawn <room>/<alias> [--harness codex|dsh|agy] [--cwd <目录>] [--role <角色>] [--name <标题>] [--model <型号>] [--effort <档位>] [--scope <目录>] [--prompt <文本>|--task-file <文件>] [--no-preamble] [--replace] [--cross-group] [--wait] [--notify|--no-notify]`：新建、登记并派首条任务。`--cwd` 须在房间范围内。Codex 默认标题是 `<room>/<alias> · <角色>`；旧版 `codex-bridge` 拒绝 `--name` 时用它的默认标题。
- `spawn-cancel <room>/<alias> --token <令牌>`：释放中断的 spawn 留下的预留，令牌见 `group show`。
- `wait <地址> [...] | @<room> [--all|--any] [--timeout <秒>] [--interval <秒>]`：等一个或多个会话这一轮结束。卡片的 `"observed": false` 表示从未看到它运行，`blocked` 表示停在审批或问题上。
- `mark-read <地址> [...] | @<room>`：session-dns 开启的未读回合都已完成时把 Codex 线程标为已读。每个目标一行：`marked`、`read`、`unsupported` 或 `kept` 加原因；`kept` 也以 0 退出。
- `dispatches [--limit N]`：最近的投递回执。

## 信箱、汇报与树

- `check [--peek]`：读新信并标为已读；每封信末尾有回复命令。
- `inbox [--sent] [--all] [--limit N]`：列信件，不改已读状态。
- `reply <ID> '<文本>'|--task-file <文件>|- [--notify|--no-notify]`：回复原发件人，不需要 `--cross-group`。回答自己拉起的会话的问题或汇报时默认 `--notify`。
- `report --done|--failed '<摘要>' [--handoff '<交接>'] [--to <地址>]`：签到并通知交给自己工作的会话。找不到对象时报 `no_parent`，用 `inbox` 看谁来过信或加 `--to`。
- `tree [<地址>|@<room>] [--live] [--watch [<秒>]]`：按拉起关系显示活跃成员、所在前端（`shown`）和未读数；`--watch` 每 3 秒重绘，Ctrl-C 结束。
- `hook claude-stop`：Claude Code 的 Stop hook。从 stdin 读 hook JSON，以其中的 `session_id` 为收件人；有还没提示过的信件时输出 `{"decision": "block", "reason": "<提示行>"}`，否则什么都不输出；从不让回合失败。安装（`settings.json` 的 `"hooks"` 下）：

  ```json
  "Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]
  ```

## 其他机器（经 ssh）

- `machine add <名称> --ssh <ssh 目的地> [--command <对方的 session-dns>]`、`machine list`、`machine remove <名称>`、`machine check <名称>`。
- `send <机器>:<地址> ...`：有身份时默认后台跟进回信（`--no-notify` 关闭）；不支持 `--wait`。`spawn`、`nudge`、`wait`、`mark-read` 只在本机。
- `sync [<机器> ...]`：取回其他机器留给本机会话的信件，然后照常 `check`。
- `on <机器> -- <命令> ...`：在那台机器上只读运行 `status`、`tree`、`read`、`search`、`resolve`、`whoami`、`dispatches` 或 `inbox`。
- 对方回复你：`reply`，或 `report --to <本机主机名>:<harness>:<ID>`。`outbox --for-host <主机> [--ack ID] [--probe HARNESS:ID]` 和 `version` 供另一台机器调用。

## 退出码与环境变量

- 退出码：`0` 成功；`1` 运行错误、投递状态为 `pending`、`unknown`、`failed`，或等待超时；`2` 用法错误。`session-dns` 不带命令时列出日常命令并以 2 退出。
- `SESSION_DNS_DB`、`SESSION_DNS_HOST`：注册库路径（默认 `~/.local/share/session-dns/registry.sqlite3`）和主机名。
- `SESSION_DNS_SESSION_VIEW`、`SESSION_DNS_CODEX_BRIDGE`、`SESSION_DNS_DSH_BRIDGE`、`SESSION_DNS_AGY`、`SESSION_DNS_HERDR`、`SESSION_DNS_ORCA`、`SESSION_DNS_SSH`：依赖命令的路径，未设置时从 PATH 找。
- `SESSION_DNS_CODEX_SOCKET`、`SESSION_DNS_DSH_SOCKET`：Codex App Server 和 DSH bridge 的 Unix socket。
- `SESSION_DNS_HOSTS`：逗号分隔的前端（`herdr`、`orca`、`claude-inbox`）；空值全部停用；未设置时启用已安装的 `herdr`、`orca`。
- `SESSION_DNS_MARK_READ=0`：不再把 Codex 线程标为已读。
- `SESSION_DNS_HELPER_INTERVAL`：后台进程的轮询间隔（秒），只能调小，供测试用。
