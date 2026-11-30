# DSH Bridge 宿主插件接入指南

`dsh-bridge` 通过运行在 DSH 宿主进程内的 Cordis 插件提供 `0600` 权限的本地 Unix socket。用 Waystone 分发时，先运行 `apply --item tool:dsh-bridge` 安装插件文件。直接使用本仓时，插件位于 checkout 下的 `bridges/dsh-bridge/plugin/index.mjs`。

## 1. 在对应 profile 的 `cordis.patch.yml` 插入插件

### `laptop`（`DeepSeek Harness.app`）

编辑 `~/.dsh/profiles/desktop/cordis.patch.yml`。将条目加入已有的 `insert` 列表，或新建下面的顶层列表项。将 `name` 换成实际插件绝对路径：

```yaml
- insert:
    - id: dsh-bridge
      name: /home/you/session-dns-public/bridges/dsh-bridge/plugin/index.mjs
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

预期返回 `{"ok":true,"version":1,"delivery":"dsh-host",...}`。若需自定义 socket 路径，可同时为宿主与 CLI 设置 `DSH_BRIDGE_SOCKET`（或通过 Waystone 目标配置的 `paths.socket` 指定）。
