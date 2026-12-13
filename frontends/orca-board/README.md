# session-dns board

Orca 右侧栏插件，只读地显示 `session-dns` 的多 agent 团队：每台机器一节，按房间分组，列出成员、宿主、角色、状态、未读、进行中（数量 · 最久年龄）、卡住原因和最近汇报。状态栏另有一项 `DNS ● N 未读 · M 卡住`。

## 只读

- 插件类型 `trusted-worker`，只申请 `settings:own`；不发终端输入、不启动 agent、不创建工作区、不联网。
- 只运行这些命令（`execFile`，不经 shell）：
  - `session-dns tree --json --live`
  - `session-dns machine list --json`
  - `session-dns on <name> -- tree --json --live`（对每台已登记机器）
- 不显示 `status_note` 或任何消息正文；唯一的操作是刷新按钮。

## 设置

`command`（session-dns 路径，空则用 `~/.local/bin/session-dns`，再找 PATH）、`refreshSeconds`（默认 30，最小 10）、`remoteRefreshSeconds`（默认 90）、`includeMachines`（默认开）。在 Orca 设置里该插件名下修改。

## 加载

`orca plugin dev load <dir>`，再核对它打印的指纹并用 `--approve <指纹>` 批准；或 `orca plugin install <dir>`。批准的权限是：本机 Node 工作进程（以你的用户权限运行）和 `settings:own`。

## 测试

```sh
node --test test/*.test.mjs   # lib/ 纯函数和采集逻辑，用合成数据
orca plugin test .     # 同上，加上 panel 与 worker 的测试
orca plugin check .    # 校验并用 src/panel.check.ts 的场景渲染面板
```
