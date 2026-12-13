# 宿主与模型

各宿主能做什么、消息怎样到达、新建会话时选哪个模型。这份表随版本和经验更新：改动一行时，同时更新该节的核对日期，并写明是实测还是读文档得到的。

## 一览

| 宿主 | 地址 | 新建会话 | 送达消息 | 读记录 | 等待与状态 |
|---|---|---|---|---|---|
| Codex | `codex:<线程 ID>` | 可以 | 排进线程队列，回合边界开始处理 | 可以 | 可以 |
| Claude Code | `claude:<会话 ID>` | 不可以 | 信件存入信箱，提示经下文三条路之一到达 | 可以，只含用户与助手的文本 | 只在 Herdr 或 Orca 里显示时可以 |
| Antigravity（agy） | `agy:<会话 ID>` | 可以 | 后台运行一轮 `agy --conversation` | 可以 | 可以 |
| DSH | `dsh:<ID>` | 可以 | 需要宿主的插件在线 | 可以 | 可以 |
| Kimi | `kimi:<ID>` | 不可以 | 不可以 | 可以 | 不可以 |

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
- 故障。受管 daemon 比 CLI 旧而调用失败时，session-dns 在没有回合运行时更新 daemon 并重试一次。不能自动修复时，错误信息写明原因和手动命令。

## Claude Code

核对：2026-12-12，实测。

- 宿主。Claude 桌面应用的 Code 标签、终端里的 `claude`、Herdr 或 Orca 的窗格。
- 送达。信件总是先存入信箱，对方运行 `session-dns check` 时读到。提示行有三条路：
  1. Stop hook。回合结束时提示一次，会话接着处理。空闲的会话要到下一次回合结束才看到。
  2. Herdr 或 Orca。会话空闲时向它的终端键入提示行。
  3. `claude-inbox`。经 Claude Code 自己的收件 socket 送达，空闲的会话会开启回合。这是未公开接口，默认关闭：`SESSION_DNS_HOSTS` 里写明 `claude-inbox`，并且接收会话的设置接受其他会话的消息。
- 模型。session-dns 不新建 Claude Code 会话，没有 `--model`。Claude Code 会话在内部用自己的 Agent 工具派子代理：常规调查和实现用 `sonnet`，工程取舍、疑难根因和独立评审用 `opus`，需要一个上下文持续推理的长研究用 `fable`。
- 未读标记。Claude 桌面应用在会话每次回合结束时加未读蓝点，应用没有关闭它的设置，会话在回合里把自己标为已读也不生效。发信的一方是桌面会话时，在结果回到自己手里后用 `mcp__ccd_sidebar__set_unread` 清除对方的蓝点。发信方是其他宿主时没有清除手段。

## Antigravity（agy）

核对：2026-12-13，实测。

- 宿主。本机的 `agy` CLI，以打印模式在后台运行。CLI 的会话存在 `~/.gemini/antigravity-cli`，Antigravity 桌面应用的会话存在 `~/.gemini/antigravity`，两边互不可见，所以 session-dns 的会话不会出现在桌面应用里。会话正被另一个 agy 进程打开时，投递返回 `target_busy`。
- 新建。`spawn --harness agy` 先跑完一轮只回复 READY 的建会话消息，最长等 180 秒。`--model` 和 `--effort` 原样传给 agy，并用于该会话之后的每一轮。回合输出在注册库同目录的 `agy/<会话 ID>.log`，结果用 `read` 核对。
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
- DSH 的提示由宿主排队。桥接插件新增 `queue`、`queue-update`、`queue-delete`（`dsh-bridge queue SESSION`、`queue-update SESSION REQUEST_ID TEXT`、`queue-delete SESSION REQUEST_ID`），只列出和改动 `placement` 为 `queued` 且带请求 ID 的项，每次先重新读 `state`；队列为空值（会话没有在线 agent）视为未知，不调用 `updateQueue`，也从不用 `cancel`。有了它，DSH 和 Codex 一样改写、撤回提示。宿主若已加载旧版插件，需要重新加载插件才有这三个动作；在那之前读不到队列，行为和以前一样，被读完的信可能留下一条过期提示。
- Kimi 会话只能登记和读历史。

## 前端

会话显示在 Herdr 或 Orca 里时，session-dns 能看到它是否空闲，并在空闲时键入一行提示。`session-dns tree` 显示每个会话在哪个前端。`SESSION_DNS_HOSTS=` 停用所有前端，`SESSION_DNS_HOSTS=herdr,orca,claude-inbox` 按名单启用。前端键入前会再看一次信是否已读（Orca 在空闲等待之后也看一次），已读则不键入。Claude Code 的 Stop 钩子在触发时才生成提示文字，所以不会过期。
