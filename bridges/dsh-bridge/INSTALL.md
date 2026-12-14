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
