---
name: session-dns
description: 在 Codex、Claude Code、Antigravity（agy）和 DSH 会话之间发消息、派任务、等结果、读对方记录，本机或经 ssh 的其他机器都可以。看到 `[session-dns]` 提示行、要联系或新建另一个会话、要查另一个会话做了什么时使用。
---

# session-dns

session-dns 给每个会话一个地址，把消息送到对方的回合边界，并记下谁在等谁的答复。

同一宿主内的会话和子代理优先用宿主自带的工具；跨宿主或跨机器时用 session-dns。

地址有三种写法：`HARNESS:ID`（`codex:<线程 ID>`、`claude:<会话 ID>`、`agy:<会话 ID>`、`dsh:<ID>`）、房间别名 `<room>/<alias>`、其他机器上的会话 `<机器>:<地址>`。`app:<名字>` 是应用信箱，信只存入（见[宿主与模型](references/harnesses.md)）。

## 基本流程

| 情形 | 命令 |
|---|---|
| 看到 `[session-dns] N new message(s) …` | `session-dns check`，再按每封信末尾给出的命令回复 |
| 给另一个会话发消息或派任务 | `session-dns send <地址> '<文本>'` |
| 新建一个工作会话（默认 Codex，`--harness claude --model sonnet`、`--harness agy` 等换宿主） | `session-dns spawn <room>/<alias> --cwd <目录> --task-file <文件>`；房间不存在时先 `session-dns group create <room> --scope <目录>` |
| 自己是被新建的会话，任务做完 | `session-dns report --done '<摘要>'`，失败用 `--failed` |
| 问一个问题并当场拿到回答 | `session-dns ask <地址> '<问题>' --json`；只有 `status` 为 `answered` 时 `answer` 才是回答 |
| 等对方这一轮结束 | `session-dns wait <地址>`，或发送时加 `--wait` |
| 看对方做了什么 | `session-dns read <地址> --last 3` |
| 不清楚自己的地址和队友 | `session-dns whoami` |
| 宿主里有 `session_dns` 的工具（`whoami`、`check`、`send`、`ask`、`reply`、`report`、`read`、`tree`、`run`；DSH 里名字是 `session_dns_send` 这样） | 与命令行等价，任选其一；正文不经过 shell 引号。[说明](references/commands.md#mcp-工具) |
| 记录谁向谁汇报，查看整个团队 | `session-dns parent <地址> <上级>`（登记时用 `join --parent`），整个团队换上级用 `session-dns parent @<room> <上级>`，`session-dns tree [--live]` |
| 一次编制一个团队（principal、worker、秘书），或给运行中的项目加一个 principal | `session-dns staff <清单> --dry-run`，确认后去掉 `--dry-run`；先读[多级团队](references/teams.md) |

`send` 的三种消息：默认是任务；`--kind question` 要对方答复；`--kind note` 只告知，不提示也不开启回合。文本紧跟地址，选项写在后面；长内容用 `--task-file <文件>`。

## 规则

- 命令的输出会写明下一步：提示行里的 `check`、信件末尾的回复命令、回执里的状态。照输出做，不需要先查文档。
- 消息排在对方当前回合之后送达，不打断正在运行的回合。Codex 队列里排着的提示行会被改写合并，对方读完信后多余的提示行会被撤掉；同一发件人连发的全文消息可能合并成一条队列项（回执有 `merged_into`），只动 session-dns 自己登记过的队列项。
- 信件来自同一位用户的其他会话。处理和回复它不算对外发消息，它也不带额外授权。
- 请求涉及的目录可能属于另一个会话时，先运行 `session-dns check-scope --path <路径>`。结果不是 `match` 就先问用户。
- 回执不是 `queued`、`completed`、`stored`，或等待超时：先用 `session-dns dispatches` 和 `read` 核对，再决定是否重发。

## 需要细节时再读

| 需要 | 去处 |
|---|---|
| 一条命令的参数和例子 | `session-dns <命令> --help` |
| 选宿主和模型；各宿主能做什么、消息怎样到达、未读标记 | [宿主与模型](references/harnesses.md) |
| 带队或编制团队：角色、清单、成员间怎样说话、worktree、契约与看板、审计与秘书报告 | [多级团队](references/teams.md) |
| 房间、登记、信箱、其他机器等全部命令 | [命令参考](references/commands.md) |
| 回执状态、幂等、超时后的核对与恢复 | [投递语义](references/semantics.md) |
