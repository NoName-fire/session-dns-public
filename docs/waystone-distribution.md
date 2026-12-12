# 通过 Waystone 分发 Session DNS

Session DNS 提供固定版本的 Python 运行时归档，其中包含 `bin/session-dns`、`src/session_dns/`、`release.json` 和 `LICENSE`。Waystone 可以单独分发 Skill、启动器和两个 Node.js bridge。注册库独立于安装目录，默认位于 `~/.local/share/session-dns/registry.sqlite3`，也可用 `SESSION_DNS_DB` 指定。 [发布脚本](../scripts/release.py)

## 1. 构建并预装固定版本

在 Session DNS 的 Git checkout 中，从指定提交构建。输出目录需已存在，`build` 从 Git 提交读取文件并输出版本、完整提交和归档 SHA-256。

```sh
version=0.1.0
archive="$PWD/session-dns-$version.tar"
python3 -B scripts/release.py build --revision HEAD --version "$version" --output "$archive"
```

把归档及对应提交的 `scripts/release.py` 送到目标机。令 `archive` 指向收到的归档，设置 `version`、`revision` 和 `sha256` 为发布时记录的三项值，再以目标账户执行。

```sh
python=/usr/bin/python3
prefix=/home/you/.local/share/session-dns
"$python" -B scripts/release.py install --archive "$archive" --version "$version" \
  --revision "$revision" --sha256 "$sha256" --python "$python" --prefix "$prefix"
"$python" -B scripts/release.py verify --archive "$archive" --version "$version" \
  --revision "$revision" --sha256 "$sha256" --python "$python" --prefix "$prefix"
```

安装器核对摘要和包内版本信息，验证 Python 3.9+ 与命令的 `--help`，然后将目录移到 `<prefix>/releases/<version>-<sha256 前 12 位>/`。输出的 `path` 给出实际目录，其中的 `install.json` 记录 `release`。已有同版安装时，安装器会复核已装内容。随后可用 `verify` 对照归档复核文件、权限和命令入口。

## 2. 在 Waystone 登记薄 item

在 Waystone 项目中建立以下目录。将同一 Session DNS 提交的 `skill/` 内容复制进来，以保证 Skill 和运行时版本配套。`INSTALL.md` 可用本页第 1 步，补充该次发布的归档来源和三项版本值。

```text
items/skill/session-dns/
├── ITEM.json
├── SKILL.md
├── INSTALL.md
├── bin/
│   └── session-dns
└── references/
    ├── commands.md
    ├── harnesses.md
    └── semantics.md
```

下面是 `ITEM.json`。把 `<full-commit>` 与 `<full-sha256>` 替换为实际值。示例对所有配置的目标启用此 item。只在部分目标安装时，可将 `scope` 改为已登记的目标名称列表，例如 `["laptop", "gpu-host"]`，并确保同一目标可选中相关依赖。

```json
{
  "id": "skill:session-dns",
  "scope": "all",
  "requires": ["skill:session-view", "tool:codex-bridge", "tool:dsh-bridge"],
  "guide": "INSTALL.md",
  "install": [{"as": "skill"}, {"as": "bin", "from": "bin/session-dns"}],
  "generated": {
    "config/python": {"from_target": "python", "format": "line"},
    "config/entry": {"from_target": "entry", "format": "line"}
  },
  "checks": [
    {"as": "executable", "from_target": "python"},
    {"as": "executable", "from_target": "entry"},
    {"as": "file", "from_target": "receipt"},
    {"as": "json-value", "from_target": "receipt", "keys": ["release"],
     "equals": {"version": "0.1.0", "revision": "<full-commit>", "sha256": "<full-sha256>"}}
  ]
}
```

将下列脚本保存为薄 item 的 `bin/session-dns`，并用 `chmod +x bin/session-dns` 保留执行权限。Waystone 的 bin 入口是软链接，启动器沿链接找到 item 目录，再读取生成的配置。

```sh
#!/bin/sh
set -eu

script_path=$0
hops=0
while [ -L "$script_path" ]; do
  hops=$((hops + 1))
  [ "$hops" -le 40 ] || { echo 'session-dns: launcher link loop' >&2; exit 1; }
  target=$(readlink "$script_path")
  case "$target" in
    /*) script_path=$target ;;
    *) script_path=$(dirname "$script_path")/$target ;;
  esac
done
base=$(CDPATH= cd -P "$(dirname "$script_path")/.." && pwd)

missing() {
  printf 'session-dns: %s. See %s/INSTALL.md\n' "$1" "$base" >&2
  exit 127
}

[ -r "$base/config/python" ] || missing 'Python is not configured'
[ -r "$base/config/entry" ] || missing 'release is not configured'
python=$(cat "$base/config/python")
entry=$(cat "$base/config/entry")
case "$python" in /*) ;; *) missing 'configured Python path must be absolute' ;; esac
case "$entry" in /*) ;; *) missing 'configured release entry must be absolute' ;; esac
[ -f "$python" ] && [ -x "$python" ] || missing 'configured Python is unavailable'
[ -f "$entry" ] && [ -x "$entry" ] || missing 'configured release entry is unavailable'
exec "$python" -B "$entry" "$@"
```

Waystone 构建器从 `items/<类型>/<名称>/ITEM.json` 发现条目，并支持上面的 `requires`、`guide`、`generated` 和 `checks`。姐妹仓库 [Waystone](https://github.com/Lastprismer/waystone) 提供 `items/skill/session-view/`。若当前 checkout 缺少 bridge 条目，将本仓的 `bridges/codex-bridge/` 和 `bridges/dsh-bridge/` 完整复制到 Waystone 的 `items/tool/` 下，保留两份 `ITEM.json`。构建还需要目标配置里已有的 `skill:session-view` 配置和有效的 `destinations.skill`、`destinations.bin`。 [Codex 条目](../bridges/codex-bridge/ITEM.json) · [DSH 条目](../bridges/dsh-bridge/ITEM.json)

下面是合入 Waystone 目标 JSON 的 `items` 中的三项示例。保留其中已有的其他条目。按目标修改解释器、Node.js、Codex 路径及版本目录，将 `<sha-prefix>` 替换为实际归档摘要的前 12 位。两个 bridge 条目默认启用于所有目标，复制后也应为相应目标补全配置。

```json
{
  "tool:codex-bridge": {
    "node": "/usr/local/bin/node",
    "codex": "/home/you/bin/codex",
    "paths": {"codex": "/home/you/bin/codex", "desktop_queue": false}
  },
  "tool:dsh-bridge": {
    "node": "/usr/local/bin/node",
    "paths": {"socket": "/home/you/.dsh/dsh-bridge/dsh-bridge.sock"}
  },
  "skill:session-dns": {
    "python": "/usr/bin/python3",
    "entry": "/home/you/.local/share/session-dns/releases/0.1.0-<sha-prefix>/bin/session-dns",
    "receipt": "/home/you/.local/share/session-dns/releases/0.1.0-<sha-prefix>/install.json"
  }
}
```

`desktop_queue` 可按目标启用。Session DNS 会将所用的 Codex socket 路径传给 bridge，投递前应确认该路径上的 App Server 正在运行。DSH 还需在对应 profile 注册宿主插件，重新启动宿主后用 `dsh-bridge health --json` 确认。 [DSH 插件接入](../bridges/dsh-bridge/INSTALL.md)

## 3. 应用和复验

归档预装后，在 Waystone checkout 中执行。将 `laptop` 换成实际目标名称，将 `/home/you/bin` 换成该目标配置的 bin 入口目录。

```sh
export PATH="/home/you/bin:$PATH"
python3 -B script/waystone.py check --target laptop --item skill:session-dns
python3 -B script/waystone.py apply --target laptop --item skill:session-dns
python3 -B script/waystone.py doctor --target laptop
```

`--item skill:session-dns` 包含它声明的依赖。前两步会检查依赖文件和可执行入口，`doctor` 会核对安装基线、链接、当前 PATH 和回执中的固定版本。若仅更新部分条目，在全量 `doctor` 输出中查看对应条目。校验已预装运行时的内容仍使用 Session DNS 的 `verify`。

在实际 harness 中确认 Skill 可发现并执行 `session-dns whoami --json`，核对运行账户、PATH 和调用者身份。更新时，从固定的新提交同步 Skill、参考资料和回执声明，再更新目标的 `entry`、`receipt`。若需要回退 CLI，先核对旧版能否打开已迁移的注册库。

如果希望 Waystone 跟踪整个预置目录的文件摘要，也可用目标配置的 `items.<ID>.local_source`。这时仓内条目目录只放 `ITEM.json`，目标机提供完整的 item 源码树。Waystone 校验的是构建时读到的目录，固定归档的版本及来源仍由发布脚本校验。
