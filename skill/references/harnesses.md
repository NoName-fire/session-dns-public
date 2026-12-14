# 宿主与模型

各宿主能做什么、消息怎样到达、新建会话时选哪个模型。这份表随版本和经验更新：改动一行时，同时更新该节的核对日期，并写明是实测还是读文档得到的。

## 一览

| 宿主 | 地址 | 新建会话 | 送达消息 | 读记录 | 等待与状态 |
|---|---|---|---|---|---|
| Codex | `codex:<线程 ID>` | 可以 | 排进线程队列，回合边界开始处理 | 可以 | 可以 |
| Claude Code | `claude:<会话 ID>` | 可以，后台运行 | session-dns 新建的会话：后台运行一轮 `claude -p --resume`。其他会话：信件存入信箱，提示经下文三条路之一到达 | 可以，只含用户与助手的文本 | session-dns 新建的会话可以；其他会话只在 Herdr 或 Orca 里显示时可以 |
| Antigravity（agy） | `agy:<会话 ID>` | 可以 | 后台运行一轮 `agy --conversation` | 可以 | 可以 |
| DSH | `dsh:<ID>` | 可以 | 需要宿主的插件在线 | 可以 | 可以 |
| Kimi | `kimi:<ID>` | 不可以 | 不可以 | 可以 | 不可以 |
| 应用信箱 | `app:<名字>` | 不可以 | 只存入信箱，由应用自己读 | 不可以 | 状态固定为 `mailbox` |

同一宿主内的会话和子代理优先用宿主自带的工具；跨宿主或跨机器时用 session-dns。

新建会话时省略 `--model` 和 `--effort` 就沿用该宿主在本机的配置。用户或项目规则指定了型号时，以它为准。

## Codex

核对：2026-12-13，Codex CLI 0.177.3，实测。

- 宿主。投递走本机受管 App Server，默认 socket 未就绪时自动启动。Mac 上，会话由 Codex 桌面应用创建，或它的写入权被别的进程占着（例如桌面应用打开过 session-dns 创建的会话）时，消息只放进该会话的队列，由占着它的进程执行。这种投递的回执状态为 `queued`，不等回合结束；之后 `wait` 和 `tree` 能看到它在别的进程里运行。
- 模型。

  | 模型 | 适合的工作 | `--effort` |
  |---|---|---|
  | `gpt-6.3-astra` | 调查、实现、验证、评审和复杂判断，默认选它 | `high` |
  | `gpt-6.1-terra` | 看图、截图、界面操作 | `medium` |

- 未读标记。由 session-dns 开启的回合结束后，session-dns 把线程标为已读。未读范围里有用户自己开启的回合、失败或被中断的回合，或线程还有回合在运行、在等待审批或回答时不动。Codex 桌面应用在下次加载线程列表时显示这个变化。桌面应用自己占着的会话是例外：它按自己内存里的状态显示蓝点，标记只改了记录，运行中的桌面应用仍显示蓝点。在桌面应用里点开该会话，或重启桌面应用后蓝点消失；重启后桌面应用按记录显示，它没有再打开的会话也不再由它占着。`session-dns mark-read <地址>` 按同样的规则手动标记，例如更早留下的标记；`SESSION_DNS_MARK_READ=0` 关闭所有标记，包括 `mark-read`。
- 故障。受管 daemon 比 CLI 旧而调用失败时，session-dns 在没有回合运行时更新 daemon 并重试一次。不能自动修复时，错误信息写明原因和手动命令。命令结果后出现 `Warning: The Codex App Server …` 时，正在运行的 App Server 比 CLI 旧或不受 `codex app-server daemon` 管理，在它上面跑的回合可能以 `modelNotFound` 等失败；按提示的命令处理，先确认没有会话还在用它，不要擅自停掉别的客户端的服务。

## Claude Code

核对：2026-12-13，Claude Code 2.1.346，实测。

- 宿主。Claude 桌面应用的 Code 标签、终端里的 `claude`、Herdr 或 Orca 的窗格，以及 session-dns 用 `claude -p` 在后台新建的会话。
- 新建。`spawn --harness claude` 自己生成会话 ID，以 `claude -p --session-id <ID>` 先跑完一轮只回复 READY 的建会话消息，最长等 180 秒；超时时回执仍带这个 ID。`--model`（如 `haiku`、`sonnet`、`opus`、`fable`）、`--effort` 和 `--name` 原样传给 `--model`、`--effort`、`-n`，模型和档位用于之后的每一轮。会话用用户自己的 Claude Code 设置运行，和用户在该目录启动的会话一样：session-dns 不传权限模式、`--settings` 或 `--bare`，也不提供选择权限模式的选项。会话不出现在 Claude 桌面应用的会话列表里；用户可以用 `claude --resume <ID>` 打开它。可执行文件取 `SESSION_DNS_CLAUDE`，否则取 `PATH` 里的 `claude`。
- 后台回合。只对 session-dns 新建的会话（注册库同目录 `claude/<ID>.json` 有记录）：每次投递在后台以记录的目录运行一轮 `claude -p --resume <ID>`，同一会话的回合依次排队，输出在 `claude/<ID>.log`，结果用 `read` 核对。回合不继承调用者的会话身份：`CODEX_THREAD_ID`、`DSH_SESSION_ID`、`ANTIGRAVITY_CONVERSATION_ID`、`CLAUDECODE`、`CLAUDE_PID`、`CLAUDE_EFFORT` 和所有 `CLAUDE_CODE_*`、`CLAUDE_AGENT_SDK_*` 变量被去掉；用户写在 `settings.json` 的 `env` 里的变量由新会话自己重新读入，只在 shell 里导出的 `CLAUDE_CODE_*` 不会传过去。回合的 Stop hook 照常运行；直接送达的消息不算未读信件，不会再引出一次提示。
- 被别处打开。另一个 Claude Code 进程（终端、桌面应用、`claude --resume`）正打开这个会话时不并发运行回合，投递按下面其他会话的方式处理。判断依据是配置目录 `sessions/` 下每个运行中的 Claude Code 进程各自写的 `<pid>.json`（含 `sessionId`，进程已退出的不算），只读取，读一次不到 1 毫秒；`claude agents --json --all` 也列出这些会话，但每次要约 1 秒。
- 提示行。session-dns 新建的会话是延迟提示，与 agy 相同，标记为 `claude/<ID>.notice`。
- 送达（其他会话）。信件总是先存入信箱，对方运行 `session-dns check` 时读到。提示行有三条路：
  1. Stop hook。回合结束时提示一次，会话接着处理。空闲的会话要到下一次回合结束才看到。
  2. Herdr 或 Orca。会话空闲时向它的终端键入提示行。
  3. `claude-inbox`。经 Claude Code 自己的收件 socket 送达，空闲的会话会开启回合。这是未公开接口，默认关闭：`SESSION_DNS_HOSTS` 里写明 `claude-inbox`，并且接收会话的设置接受其他会话的消息。
- 模型。常规调查和实现用 `sonnet`，工程取舍、疑难根因和独立评审用 `opus`，需要一个上下文持续推理的长研究用 `fable`，简单短任务用 `haiku`。这条也适用于 Claude Code 会话在内部用自己的 Agent 工具派子代理。
- 未读标记。后台会话不在桌面应用里，没有蓝点。Claude 桌面应用在会话每次回合结束时加未读蓝点，应用没有关闭它的设置，会话在回合里把自己标为已读也不生效。发信的一方是桌面会话时，在结果回到自己手里后用 `mcp__ccd_sidebar__set_unread` 清除对方的蓝点。发信方是其他宿主时没有清除手段。

## Antigravity（agy）

核对：2026-12-13，实测。

- 宿主。本机的 `agy` CLI，以打印模式在后台运行。CLI 的会话存在 `~/.gemini/antigravity-cli`，Antigravity 桌面应用的会话存在 `~/.gemini/antigravity`，两边互不可见，所以 session-dns 的会话不会出现在桌面应用里。会话正被另一个 agy 进程打开时，投递返回 `target_busy`。
- 新建。`spawn --harness agy` 先跑完一轮只回复 READY 的建会话消息，最长等 180 秒。`--model` 和 `--effort` 原样传给 agy，并用于该会话之后的每一轮。回合输出在注册库同目录的 `agy/<会话 ID>.log`，结果用 `read` 核对。
- ssh 登录里新建。桌面机器上，在 ssh 登录里启动的 `agy`（设了 `SSH_CLIENT` / `SSH_CONNECTION`）会去文件存储里找登录凭据，报 "authentication failed or timed out"；去掉这两个变量就用桌面的登录。经 ssh 登录的 Linux 服务器则需要它们。所以 `spawn --harness agy` 先按给定的环境运行；只有在其中一个变量存在且失败是认证错误时，才去掉这两个变量再跑一次。这时结果带 `warnings`（说明已去掉 ssh 变量重跑，之后的回合也这样），会话的 spawn 记录写下 `without_ssh: true`，session-dns 在该会话里开的之后每个回合都不带它们。重跑也失败时错误里写 `(also after a retry without the ssh variables)`。不是 session-dns 建的会话不重试。
- 模型。`agy models` 列出当前可用的型号。

  | 模型 | 适合的工作 |
  |---|---|
  | `gemini-4-neon-high` | 日常编码和代理工作，默认选它 |
  | `gemini-4-neon-xhigh` | 架构、疑难调试、要求高的评测和需要深度推理的长任务 |
  | `gemini-4-hydrogen-medium` | 范围明确的执行类子任务，速度和成本优先 |
  | `gemini-4-carbon-high` | 可以接受较慢响应的开放式长任务 |

- 提示行。agy 是延迟提示：后台回合持有会话的回合锁之后、启动 `agy` 之前，向 session-dns 要此刻该发的提示；信已被读完就不开回合，日志 `agy/<会话 ID>.log` 记下原因。等待中的提示用 `agy/<会话 ID>.notice` 标记，已有一条时新的并入。询问失败时发出原来的文字。
- 未读标记。不需要处理。后台回合不写入“已看”或“未读”标注，`agy conversations list` 没有未读列，桌面应用的侧栏里也没有这些会话。

## DSH 与 Kimi

- DSH 需要本机正在运行的桌面或 Web 宿主，并启用 Cordis 插件。新建时沿用宿主的默认 preset、模型和推理设置。显式传 `--model` 或 `--effort` 可能改掉宿主的默认配置。
- 桌面应用和 `dsh web` 可以同时运行，各自在 profile 的 `cordis.patch.yml` 里登记同一个插件。先启动的宿主占用默认 socket，后启动的在旁边监听 `dsh-bridge-<profile>.sock`。没有指定 socket 时，请求发给已经加载该会话的宿主；没有宿主加载它，或是新建会话时，发给桌面应用；桌面应用没有运行时发给还在的那个宿主。用 `--socket`、`DSH_BRIDGE_SOCKET` 或 `SESSION_DNS_DSH_SOCKET` 指定了 socket 时只用指定的那个。`dsh-bridge health --json` 的 `profile` 说明回答的是哪个宿主。
- DSH 的提示由宿主排队。桥接插件新增 `queue`、`queue-update`、`queue-delete`（`dsh-bridge queue SESSION`、`queue-update SESSION REQUEST_ID TEXT`、`queue-delete SESSION REQUEST_ID`），只列出和改动 `placement` 为 `queued` 且带请求 ID 的项，每次先重新读 `state`；队列为空值（会话没有在线 agent）视为未知，不调用 `updateQueue`，也从不用 `cancel`。有了它，DSH 和 Codex 一样改写、撤回提示。宿主若已加载旧版插件，需要重新加载插件才有这三个动作；在那之前读不到队列，行为和以前一样，被读完的信可能留下一条过期提示。
- 同一个插件还把 session-dns 的工具注册进 DSH（`session_dns_send`、`session_dns_run` 等）。调用者是发起调用的 DSH 会话，由宿主给出。工具定义在宿主启动时读取，插件更新后要重启 DSH 宿主才生效。
- Kimi 会话只能登记和读历史。

## 应用信箱

核对：2026-12-13，实测。

- 是什么。`app:<名字>`（1 到 64 个小写字母、数字、`-` 或 `_`）是一个应用的信箱，例如前端界面，不是会话。它像会话一样加入房间：`session-dns join <room>/<alias> app:<名字> --role <角色>`，之后可以用房间别名或 `app:<名字>` 指称。
- 送达。发给它的信一律存入信箱，回执状态为 `stored`。session-dns 不提示它、不唤醒任何前端、不排进任何宿主，也不把它计入提示合并或催促的计数。
- 不适用的命令。`nudge` 和 `spawn --harness app` 被拒绝；`read`、`search` 报 `no_transcript`；`wait`、`status --live`、`tree --live` 直接给出状态 `mailbox`，不调用任何宿主或前端。
- 成员看到的。应用发来的信和其他信一样，信头写应用的房间别名，未加入房间时写 `app:<名字>`；成员照常用 `reply` 回复、用 `report` 汇报。

### 给前端作者

- 应用只用 `--self app:<名字>` 表明身份，没有环境变量。应用先加入房间，信头和 `tree` 里才显示别名。
- 以应用身份发信、派任务或新建会话：`session-dns send <地址> '<文本>' --self app:<名字> --json`；`session-dns spawn <room>/<alias> --cwd <目录> --prompt '<任务>' --self app:<名字>`，应用就是新会话的派活方，对方的 `report` 回到应用的信箱。
- 读信：`session-dns inbox --self app:<名字> --json` 列出未读信，不标记已读；`session-dns check --self app:<名字> --json` 取出未读信并标为已读。只想知道有没有新信，用 `inbox --json` 的 `unread`（未读数），或 `inbox --since <上次见到的信 ID> --json`，按时间先后列出那封之后的信；`--all` 连已读的也列。
- 每封信的 JSON 字段：`id`、`kind`（`task`、`question`、`note`、`reply`、`done`、`failed`、`settled`）、`from_native` 和 `from_ref`（发件人的地址和房间别名）、`to_native` 和 `to_ref`、`room`、`reply_to`（回复的是哪封）、`body`、`created_at`、`read_at`、`delivery_status`。
- 回复某封信：`session-dns reply <信 ID> '<文本>' --self app:<名字>`。

## 前端

会话显示在 Herdr 或 Orca 里时，session-dns 能看到它是否空闲，并在空闲时键入一行提示。`session-dns tree` 显示每个会话在哪个前端。`SESSION_DNS_HOSTS=` 停用所有前端，`SESSION_DNS_HOSTS=herdr,orca,claude-inbox` 按名单启用。前端键入前会再看一次信是否已读（Orca 在空闲等待之后也看一次），已读则不键入。Claude Code 的 Stop 钩子在触发时才生成提示文字，所以不会过期。
