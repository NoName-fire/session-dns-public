# Session DNS 的 CLI、Skill 与 MCP

Session DNS 通过 Python 3.9+ 标准库实现 `Service`。用户与脚本可以直接运行 `bin/session-dns`，agent 从随仓提供的 Skill 了解何时调用。CLI 默认输出简短路由卡，`--json` 提供同一结果的结构化表示。 [命令入口](../bin/session-dns) · [Skill](../skill/SKILL.md)

## 跨 harness 的共同入口

各 harness 通过 shell 环境提供会话身份。身份变量同时存在时，用 `--self HARNESS:ID` 选定调用者。普通终端也可用这个参数指定身份。

| Harness | 调用者身份 | 本机能力 |
| --- | --- | --- |
| Codex | `CODEX_THREAD_ID` | 历史、实时状态、创建和排队投递 |
| DSH | `DSH_SESSION_ID` | 历史，以及由本机宿主插件提供的实时状态、创建和排队投递 |
| AGY | `ANTIGRAVITY_CONVERSATION_ID` | 历史与本机实时状态，以及经 `agy` CLI 的创建和排队投递 |
| Kimi | `--self kimi:ID` | 历史与记录时间 |
| Claude Code | `CLAUDE_CODE_SESSION_ID` | 进程内离线读取的主对话文本 |

历史经 `session-view` 读取，Codex 和 DSH 各自用 bridge 写入，AGY 用 `agy` CLI 写入。CLI 通过当前用户的环境、PATH 和可访问的本机端点运行。宿主的 shell 审批、沙箱和文件权限仍然适用。 [配置与能力](../README.md) · [状态与协议](architecture.md)

## 三种接入方案

| 维度 | CLI + Skill | MCP Server | CLI 和 MCP 共用 Service |
| --- | --- | --- | --- |
| 上下文 | Skill 说明提示调用时机，命令按需返回短卡片或明细 | 客户端按自身策略加载工具描述和 schema | 客户端按所需入口加载描述 |
| 部署 | 安装命令和 Skill，确保命令与本机依赖可访问 | 各客户端注册服务，核对进程环境、身份和本机路径 | shell 沿用 CLI，有协议需求的客户端可另注册 MCP |
| 审批 | 宿主控制 shell 调用，Service 校验路由和作用域 | 宿主可按工具审批，服务进程仍需本机文件与 socket 权限 | 两种入口由宿主各自审批，共用业务校验 |
| 结构化返回 | 脚本解析 `--json` 与退出码 | 工具可声明输入与输出 schema | 两种协议共用结果字段和错误定义 |
| 维护 | 命令契约、SQLite 和适配器 | 工具契约、协议与服务生命周期，还需适配客户端 | 保留两种外部契约，共用 SQLite 和适配器 |

当前调用主要发生在同机 shell。`whoami` 帮 agent 找同组成员，`check-scope --path …` 核对工作范围。解析参数、输出和退出码属于 CLI。身份、路径、路由守卫、队列和账本归 `Service`。可用 `--help` 查询完整参数。 [CLI](../src/session_dns/cli.py) · [Service](../src/session_dns/service.py)

## MCP 入口

`session-dns mcp` 是上表最后一列的入口，两种入口共用注册库、适配器和业务校验：标准输入输出上的服务，或带令牌的本机 HTTP 服务。它提供九个工具，其中 `run` 运行任意命令，所以两种入口能做的事相同。[用法、调用者身份、时限和防护](mcp.md)

实现没有在服务进程里构造 `Service`，而是每次工具调用运行一条 `session-dns` 命令：

- 升级后不需要重启服务或已打开的会话，实际运行的总是当前安装的命令。
- 调用之间互不阻塞，超时的调用结束子进程即可。
- 命令行的参数解析、输出格式、退出码和广告的后续命令原样可用，不存在第二套契约。

代价是每次调用多一次进程启动，与从 shell 调用相同。

长期运行的服务，启动环境只代表启动它的人。调用者因此按每次调用确定：工具参数、请求的 `_meta`（Codex 的线程、Antigravity 的会话）、HTTP 请求头，最后才是服务启动时的身份。Claude Code 只在它启动的服务进程环境里给出会话 ID，所以用标准输入输出的服务。
