# DSH Bridge 宿主插件接入指南

`dsh-bridge` 通过运行在 DSH 宿主进程内的 Cordis 插件提供 `0600` 权限的本地 Unix socket。用 Waystone 分发时，先运行 `apply --item tool:dsh-bridge` 安装插件文件。直接使用本仓时，插件位于 checkout 下的 `bridges/dsh-bridge/plugin/index.mjs`。

## 1. 在对应 profile 的 `cordis.patch.yml` 插入插件

### `laptop`（`DeepSeek Harness.app`）

编辑 `~/.dsh/profiles/desktop/cordis.patch.yml`。将条目加入已有的 `insert` 列表，或新建下面的顶层列表项。将 `name` 换成实际插件绝对路径：

```yaml
- insert:
    - id: dsh-bridge
      name: /home/you/session-dns/bridges/dsh-bridge/plugin/index.mjs
```

首次注册在下次启动 **DeepSeek Harness.app** 时生效。

### `gpu-host`（`dsh web`）

编辑 `~/.dsh/profiles/web/cordis.patch.yml`。沿用上面的 `insert` 写法并保留已有的插件条目。通过 Waystone 安装时，将 `name` 指向已分发的插件：

```yaml
- insert:
    - id: dsh-bridge
      name: /home/you/.local/share/waystone/items/tool/dsh-bridge/plugin/index.mjs
```

首次注册在下次启动 `dsh web` 时生效。其他目标使用对应 profile 和目标配置的 `root`。

## 2. 验证插件在线

重启宿主后，运行：

```sh
ls -la ~/.dsh/dsh-bridge/dsh-bridge.sock
dsh-bridge health --json
```

预期返回 `{"ok":true,"version":1,"delivery":"dsh-host",...,"profile":"desktop"}`，`profile` 是回答的那个宿主的 profile。若需自定义 socket 路径，可同时为宿主与 CLI 设置 `DSH_BRIDGE_SOCKET`（或通过 Waystone 目标配置的 `paths.socket` 指定）。

## 3. 两个宿主同时运行

桌面应用和 `dsh web` 可以各自登记插件并同时运行。先启动的宿主监听默认的 `~/.dsh/dsh-bridge/dsh-bridge.sock`，后启动的监听同目录下的 `dsh-bridge-<profile>.sock`（例如 `dsh-bridge-web.sock`）。用 `DSH_BRIDGE_SOCKET`、插件配置的 `socket` 或 Waystone 的 `paths.socket` 指定了路径的宿主只用那一个路径，已被占用时不另选。

`dsh-bridge` 没有用 `--socket`、环境变量或配置指定 socket 时自己选宿主：

- 针对某个会话的请求（`status`、`send`、`turn`、队列操作）发给已经加载该会话的宿主；
- 新建会话，以及没有宿主加载的会话，发给桌面应用；桌面应用没有运行时发给另一个宿主；
- 只有一个宿主在运行时不做探测。

```sh
ls ~/.dsh/dsh-bridge/
dsh-bridge health --json
dsh-bridge health --json --socket ~/.dsh/dsh-bridge/dsh-bridge-web.sock
```

## 4. 会话里的 session-dns 工具

插件同时把 session-dns 的九个命令注册成 DSH 的原生工具，名字是 `session_dns_whoami`、`session_dns_send` 这样。每次调用由插件填入调用它的会话，模型不能改调用者。插件按这个顺序找 `session-dns` 命令：插件配置的 `sessionDns`（一个命令行词的列表）、环境变量 `SESSION_DNS_COMMAND`、Waystone 的 `config/paths.json`、`PATH`、`~/.local/bin/session-dns`。找不到命令时不注册工具，桥接的其余功能不受影响；在插件配置里写 `tools: false` 可以关掉工具：

```yaml
- insert:
    - id: dsh-bridge
      name: /home/you/session-dns/bridges/dsh-bridge/plugin/index.mjs
      config:
        sessionDns: [/home/you/.local/bin/session-dns]
```

插件在宿主启动时加载，更新插件文件或 session-dns 之后要重启 DSH 宿主。

## 5. Windows

Windows 上 Node 不能用 Unix socket，插件改为监听命名管道：默认 `\\.\pipe\dsh-bridge-<用户>`，后启动的宿主监听 `\\.\pipe\dsh-bridge-<用户>-<profile>`，`dsh-bridge` 列出 `\\.\pipe\` 找到它们，选宿主的规则同第 3 节。`<用户>` 由账户名写成：ASCII 字母转小写，`a-z` 和 `0-9` 照写，其余字符的每个 UTF-8 字节写成 `_` 加两位十六进制，例如 `Ann` 写成 `ann`，`ann-may` 写成 `ann_2dmay`，`a b` 写成 `a_20b`。这一段不含 `-`，所以两个账户不会得到同一个管道名，`ann` 找第二个宿主时也不会把 `ann-may` 的管道算进来。`DSH_BRIDGE_SOCKET`、`--socket` 和插件配置的 `socket` 在 Windows 上只接受 `\\.\pipe\...`。管道随宿主退出消失，不需要 chmod 或清理。

**同一台 Windows 机器上的其他账户可以冒充你的 DSH 宿主。** 所有账户都能列出和创建命名管道，`dsh-bridge` 不核对管道是哪个账户建的。另一个账户可以抢在你的宿主之前建好 `\\.\pipe\dsh-bridge-<你的用户>`，或者在旁边建 `\\.\pipe\dsh-bridge-<你的用户>-desktop`。你的宿主拿不到默认名时会改用旁边的名字，`dsh-bridge` 则可能选中对方的管道：把提示词原文交给对方，并把对方编造的回复当作 DSH 的回复。这一版不防这种抢占，只在没有其他人能登录或运行程序的 Windows 机器上使用这个插件。反方向上，管道用 Windows 给命名管道的默认权限：按 Windows 文档，其他账户只能只读打开，发不了请求；管理员和 LocalSystem 不受此限。

profile 在 `%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml`，`name` 写插件的绝对路径：

```yaml
- insert:
    - id: dsh-bridge
      name: C:\Users\you\session-dns\bridges\dsh-bridge\plugin\index.mjs
```

`bin/dsh-bridge` 是 sh 脚本，Windows 上直接用 node 运行入口来验证：

```powershell
Get-ChildItem \\.\pipe\ | Where-Object Name -like 'dsh-bridge-*'
node C:\Users\you\session-dns\bridges\dsh-bridge\lib\entry.mjs health --json
```

session-dns 工具：在插件配置、`SESSION_DNS_COMMAND` 和 `config/paths.json` 之后，插件在 `PATH` 里找 `session-dns.exe`，再找 `%USERPROFILE%\.local\bin\session-dns.exe`。不用 `.cmd` 或 `.bat`：Node 只能经 shell 运行它们，shell 会解析传给它的参数。
