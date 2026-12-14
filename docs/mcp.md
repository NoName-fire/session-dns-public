# MCP 入口

`session-dns mcp` 把命令行的命令作为 MCP 工具提供。它不保存路由状态：每次工具调用运行一条 `session-dns` 命令，返回命令打印的内容。注册库、投递、信箱和后台进程都与命令行共用，两种入口的行为相同。 [实现](../src/session_dns/mcp.py) · [测试](../tests/test_mcp.py)

宿主能运行 shell 时，命令行和 MCP 工具等价，任选其一。MCP 工具有三处不同：消息正文走标准输入，不经过 shell 引号；服务在宿主的沙箱之外运行；调用者由宿主报告，不需要 `--self`。

## 两种用法

| 用法 | 命令 | 适合 |
| --- | --- | --- |
| 标准输入输出 | `session-dns mcp` | 宿主为每个会话启动一个服务。没有端口和令牌 |
| 本机 HTTP | `session-dns mcp --listen 127.0.0.1:8787` | 一个常驻进程服务多个客户端：面板、其他工具、经专用网络访问的设备 |

HTTP 服务只有一个端点 `/mcp`，每个 POST 回一个 JSON，不开服务端发起的流。`GET /healthz` 不需要令牌，只回 `{"ok": true}`。

```sh
# Codex
codex mcp add session_dns -- session-dns mcp
# Claude Code
claude mcp add --scope user session_dns -- session-dns mcp
# Antigravity
agy mcp add session_dns session-dns mcp
```

`SESSION_DNS_MCP_COMMAND` 指定工具调用实际运行的命令（按 shell 规则分词），默认是服务自身所在的程序。把它设为会随升级切换的安装入口后，升级 session-dns 不需要重启已经打开的会话。

## 工具

| 工具 | 对应命令 | 说明 |
| --- | --- | --- |
| `whoami` | `whoami [--live]` | 调用者的地址、房间、队友和未读数 |
| `check` | `check [--brief] [--id ID]` | 读新信并标为已读 |
| `send` | `send REF - [--kind …] [--wait]` | 正文为 `text` |
| `ask` | `ask REF -`，或 `ask --dispatch ID` | 到时限仍无回答时，输出里有 dispatch ID，再用 `dispatch` 调一次 |
| `reply` | `reply ID -` | |
| `report` | `report --done\|--failed SUMMARY [--handoff …] [--to REF]` | |
| `read` | `read REF [--outline\|--last N\|--first N\|--from I --count N]` | 续页按输出里的 `Next:` 一行用 `run` |
| `tree` | `tree [REF\|@GROUP] [--live] [--all] [--subagents]` | |
| `run` | 任意命令 | `argv` 是 `session-dns` 之后的词，命令在最前，选项在后；`stdin` 供 `-` 参数读取；`cwd` 为绝对目录 |

`run` 覆盖其余全部命令，例如 `{"argv": ["spawn", "room/be", "--cwd", "/work/app", "--task-file", "-"], "stdin": "…"}`。`["--help"]` 列出命令，`[命令, "--help"]` 列出一条命令的参数。

`run` 的 `argv` 以命令开头，带子命令时子命令是第二个词，例如 `["tree", "--json"]`、`["group", "list"]`。`["--json", "tree"]` 会被拒绝并提示写法：选项后面的词可能被解析成选项的值，只有开头的位置能确定实际运行的命令。

不经这个入口运行的：`mcp`、`hook`、`late-notice`，带 `--watch` 的命令，以及逐次指定 `--db`、`--host`（注册库和主机名在服务启动时确定）。`on MACHINE -- 命令` 里交给对方的命令同样受这三项限制。

工具的参数只接受列出的名字，写错的参数名会报错而不是被忽略。参数里不能有 NUL 字符。

命令退出码为 1 或 2 时结果带 `isError`，文本是命令的错误输出加一行 `(exit N)`。`ask` 用 3 及以上表示“还没有回答”这类结果，不算调用失败。输出超过 100000 个字符时截断并注明。

## 调用者是谁

命令行从宿主放进 shell 的环境变量认出调用者。MCP 服务按下面的顺序取第一个有值的：

1. 工具参数 `self`（`HARNESS:ID`）；`run` 的 `argv` 里写了 `--self` 时以它为准。
2. 请求的 `_meta["session-dns/self"]`。
3. 宿主在 `_meta` 里报告的会话：Codex 的 `threadId`（客户端为 Codex 时），Antigravity 的 `antigravity.google/conversation_id`。子代理的调用带的是子代理自己的会话。
4. HTTP 请求头 `X-Session-Dns-Self`。
5. 服务启动参数 `--self`，例如面板用的 `app:<名字>`。
6. 服务启动时的环境变量，仅在 `--identity env` 时使用。不带 `--listen` 时这是默认值。

Claude Code 不在 `_meta` 里报告会话，而是给它启动的标准输入输出服务设置 `CLAUDE_CODE_SESSION_ID`，所以 Claude Code 用第一种用法。它的子代理与主会话共用同一个服务，记为主会话；用 `--continue` 或不带 ID 的 `--resume` 恢复的会话，这个变量可能仍是启动时的 ID，与命令行相同。

带 `--listen` 的服务默认丢弃自己启动时的会话变量（`--identity none`）：那只说明是谁启动了它。

和 `--self` 一样，这里的身份是同一用户本机会话之间的协作约定，用来防止误发，不是鉴权。

| 宿主 | 报告方式 | 可用的用法 |
| --- | --- | --- |
| Codex | 每次调用的 `_meta.threadId` | 两种 |
| Antigravity | 每次调用的 `_meta["antigravity.google/conversation_id"]` | 两种 |
| Claude Code | 服务进程的 `CLAUDE_CODE_SESSION_ID` | 标准输入输出 |
| DSH | 它的 MCP 客户端不报告（服务进程的环境被清洗，`_meta` 里没有会话） | 不登记 MCP 服务；由 dsh-bridge 插件注册同一组工具，见下节 |

## DSH

DSH 的 MCP 客户端为整个宿主进程只启动一个服务，调用时不带会话信息，所以 DSH 不登记 `session-dns mcp`。已经装在 DSH 里的 [dsh-bridge 插件](../bridges/dsh-bridge/plugin/index.mjs)在宿主启动时运行 `session-dns mcp tools` 取得工具定义，把每个工具注册为 DSH 的原生工具，名字加前缀 `session_dns_`（`session_dns_send`、`session_dns_run` 等）。会话调用工具时，DSH 把发起调用的 agent 交给插件，插件运行：

```sh
session-dns mcp call send --self dsh:<会话 ID> --call-timeout 240   # 参数以 JSON 从标准输入给出
```

输出是 `{"text": …, "isError": …}`，与 MCP 服务对同一次调用的回答相同。调用者因此由 DSH 自己给出，子代理的调用带的是子代理的会话。

- 带 `--self` 的 `mcp call` 把调用者固定下来：参数里再带 `self`，或 `run` 的 `argv` 里再带 `--self`，这次调用会被拒绝。插件注册的工具因此没有 `self` 参数。
- 调用被取消或超过 DSH 的时限时，插件结束 `mcp call` 进程；`mcp call` 收到信号后先结束它启动的那条命令（先中断，几秒后连同其子进程一起杀掉），再退出。
- `tools` 和 `call` 要紧跟在 `mcp` 后面，选项写在它们之后。

- 插件按这个顺序找 `session-dns`：插件配置里的 `sessionDns`（字符串，或 `[程序, 参数…]`）、环境变量 `SESSION_DNS_COMMAND`、生成的 `config/paths.json` 的 `sessionDns`、`PATH`、`~/.local/bin/session-dns`。找不到，或找到的版本没有 `mcp tools`，就不注册工具并在日志里说明，桥接的其余功能不受影响。
- 插件配置 `tools: false` 关闭工具注册。
- 工具定义在宿主启动时读取一次；升级 session-dns 后新增的工具要到 DSH 宿主重启后才出现，已有工具的行为随命令升级立即更新。
- 宿主没有工具注册服务（例如不加载会话控制的 profile）时，插件不注册工具。

`mcp tools` 和 `mcp call` 不启动服务，也可以供别的自己注册工具的宿主使用。

## 时限

每次调用最长 `--call-timeout` 秒，默认 55，低于各宿主里最短的工具调用上限。等待其他会话的命令（`ask`、`wait`，带 `--wait` 的 `send`、`spawn`、`audit`）得到比它短 10 秒的 `--timeout`：到时返回的是命令自己的超时结果，其中写明怎样再看。已经给出且更短的 `--timeout` 保持不变。只服务一个宿主时可以调高，例如 Codex 的工具调用上限是 300 秒，可用 `--call-timeout 240`。

调用到时限仍未结束时，服务先中断命令，让它收尾（关闭它启动的临时 Codex App Server、ssh 连接），几秒后结束它的整个进程组。结果说明命令可能已经生效，重发前先用 `dispatches` 或 `read` 核对。`on` 没有自己的时限参数，对方机器慢时会在这里被结束。

## HTTP 服务的防护

持有令牌等于能以运行服务的用户身份使用整条 `session-dns` 命令行：让本机会话执行任务，用 `--task-file` 读取该用户可读的文件，在已登记的机器上经 ssh 运行命令，或登记新的机器。按 shell 权限对待这个令牌，只读实例除外。

- 每个请求须带 `Authorization: Bearer <令牌>`。令牌在 `--token-file` 指定的文件里，默认是注册库同目录的 `mcp-token`；文件不存在时生成，权限 0600。文件能被其他用户读取时服务拒绝启动。`session-dns mcp --print-token` 打印令牌文件的路径。
- `Host` 和 `Origin` 只接受回环地址、监听地址和 `--allow-host` 列出的名字，其余回 403，`/healthz` 也一样。浏览器里的网页因此不能用自己控制的域名访问这个端口，也探测不到它。
- 连接 30 秒内没有发完请求或收走回答就被关闭。每个请求只含一条消息，批量请求回 400。
- 监听非回环地址时，启动信息会写明其他机器可以访问。
- 日志写到标准错误，只有时间、来源地址、工具名和耗时，没有正文。
- `--read-only` 只提供 `whoami`、`read`、`tree`，以及 `run` 下的只读命令（`status`、`resolve`、`search`、`digest`、`inbox`、`dispatches`、`check-scope`、`suggest`、`version`、`charter`、`on`、`group list|show`、`machine list`）。它不能发信、新建会话、改房间或登记机器，不把信标为已读，也不接受写文件的 `--out`。`wait` 会清除宿主的未读标记，所以不在其中。给面板和只需要查看的设备用，并使用单独的令牌文件。

## 协议

服务支持 MCP `2026-07-28`（没有握手，每个请求在 `_meta` 里带协议版本；`server/discover` 返回能力和说明；正文是这一版的 HTTP 请求必须带 `MCP-Protocol-Version`、`Mcp-Method`、`Mcp-Name` 三个头，并与正文一致）和之前以 `initialize` 开始的 `2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`。只实现工具：`tools/list` 和 `tools/call`，以及 `ping`。不处理取消通知：已经开始的调用会运行到结束或时限。它不向客户端推送；新信的提示仍由队列、Stop 钩子和前端宿主送达。
