# session-dns board

Orca 右侧栏插件，显示 `session-dns` 的多 agent 团队：每台机器一节，按房间分组，列出成员、宿主、角色、状态、未读、进行中（数量 · 最久年龄）、卡住原因和最近汇报。状态栏另有一项 `DNS ● N 未读 · M 卡住`。

## 能做什么，不能做什么

- 插件类型 `trusted-worker`，只申请 `settings:own`；不发终端输入、不向任何会话发送内容、不启动 agent、不创建工作区、不联网。
- 读取数据只运行这些命令（`execFile`，不经 shell）：
  - `session-dns tree --json --live`
  - `session-dns machine list --json`
  - `session-dns on <name> -- tree --json --live`（对每台已登记机器）
- 不显示 `status_note` 或任何消息正文。
- 不再是严格只读：除刷新外，还有一个操作，打开成员的会话（选中成员行后按回车，或双击；名字后带 `›` 的行可以打开）。为此只运行下面几种命令，且只在你操作时运行：
  - `orca terminal switch --terminal <句柄>`：该成员在本机 Orca 终端里显示时（`shown` 为 `orca <句柄>`），让 Orca 显示那个终端。
  - `/usr/bin/open claude://claude.ai/epitaxy/local_<uuid>`（仅 macOS）：本机 Claude 桌面应用里显示的 Claude Code 会话。桌面应用自己的会话编号和 Claude Code 的会话 ID 不同，工作进程每次本机刷新时只读桌面应用的会话文件（`~/Library/Application Support/Claude/claude-code-sessions/*/*/local_<uuid>.json` 里的 `cliSessionId`）来对应，从不写入；这是应用的私有格式，读不懂的文件直接跳过。
  - `/usr/bin/open codex://threads/<uuid>`（仅 macOS）：Codex 会话。其他机器上的成员再加 `?hostId=<主机ID>`，主机 ID 默认按 `machine list` 里那台机器的 SSH 目的地推出（`remote-ssh-discovered:<目的地>`），设置 `codexHosts` 里有对应项时以设置为准。
- 面板只告诉工作进程机器名和成员的 `ref`；工作进程在自己保存的快照里查出该成员，自己决定运行哪条命令。面板给的 ID 或 URL 一概不用。句柄和 UUID 先过严格格式检查，主机 ID 经 `encodeURIComponent`。
- 开在终端里或其他机器上的 Claude Code 会话、agy、DSH、kimi，以及显示在 Orca 以外前端的会话，暂时没有链接可打开；点击只会提示原因。Claude Code 的 `claude --desktop --resume` 只能在交互终端里用，并且拒绝正在运行的会话，所以没有采用。

## 设置

`command`（session-dns 路径，空则用 `~/.local/bin/session-dns`，再找 PATH）、`refreshSeconds`（默认 30，最小 10）、`remoteRefreshSeconds`（默认 90）、`includeMachines`（默认开）、`codexHosts`（其他机器的 Codex 主机 ID，每行或用逗号分隔一项：`机器名=主机ID`，例如 `mini=remote-ssh-discovered:example-host`；只在自动推出的主机 ID 不对时才需要填）。在 Orca 设置里该插件名下修改。

## 加载

`orca plugin dev load <dir>`，再核对它打印的指纹并用 `--approve <指纹>` 批准；或 `orca plugin install <dir>`。批准的权限是：本机 Node 工作进程（以你的用户权限运行）和 `settings:own`。

## 测试

```sh
node --test test/*.test.mjs   # lib/ 纯函数和采集逻辑，用合成数据
orca plugin test .     # 同上，加上 panel 与 worker 的测试
orca plugin check .    # 校验并用 src/panel.check.ts 的场景渲染面板
```
