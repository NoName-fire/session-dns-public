import os
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import portable
from .models import Error


# subprocess selectors can convert seconds to signed 32-bit milliseconds.
MAX_DISCOVERY_TIMEOUT = (2**31 - 1) // 1000


def discovery_timeout(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 < value <= MAX_DISCOVERY_TIMEOUT):
        raise Error("invalid_timeout", f"--timeout must be positive and at most {MAX_DISCOVERY_TIMEOUT} seconds.")
    return float(value)


def binary(variable, name, *fallbacks):
    selected = os.environ.get(variable) or portable.which(name)
    if selected:
        return selected
    paths = [str(Path(path).expanduser()) for path in fallbacks]
    return next((path for path in paths if portable.which(path)), paths[0])


@dataclass(frozen=True)
class Config:
    db: str
    host: str
    session_view: str
    codex_bridge: str
    socket_path: str
    agy_address: Optional[str] = None
    agy_token: Optional[str] = None
    dsh_bridge: Optional[str] = None
    dsh_socket: Optional[str] = None
    agy: Optional[str] = None
    # Set when socket_path is the managed Codex daemon's default socket under this directory.
    codex_home: Optional[str] = None
    # Comma-separated host names (SESSION_DNS_HOSTS). None selects the default list; empty disables hosts.
    hosts: Optional[str] = None
    herdr: Optional[str] = None
    orca: Optional[str] = None
    # The ssh executable that reaches other machines (SESSION_DNS_SSH).
    ssh: Optional[str] = None
    # Whether a turn session-dns started is marked read in its harness once it ends (SESSION_DNS_MARK_READ=0
    # turns it off).
    mark_read: bool = True
    # The claude CLI that runs turns of the Claude Code sessions session-dns creates (SESSION_DNS_CLAUDE).
    claude: Optional[str] = None

    @classmethod
    def from_env(cls, db=None, host=None):
        env = os.environ
        codex_home = Path(env.get("CODEX_HOME") or "~/.codex").expanduser()
        return cls(
            str(Path(db or env.get("SESSION_DNS_DB") or
                     "~/.local/share/session-dns/registry.sqlite3").expanduser().absolute()),
            host or env.get("SESSION_DNS_HOST") or socket.gethostname().split(".")[0],
            binary("SESSION_DNS_SESSION_VIEW", "session-view", "~/.codex/skills/session-view/bin/session-view"),
            binary("SESSION_DNS_CODEX_BRIDGE", "codex-bridge",
                   "~/.local/bin/codex-bridge", "~/bin/codex-bridge"),
            env.get("SESSION_DNS_CODEX_SOCKET") or str(codex_home / "app-server-control/app-server-control.sock"),
            env.get("ANTIGRAVITY_LS_ADDRESS"),
            env.get("ANTIGRAVITY_CSRF_TOKEN"),
            binary("SESSION_DNS_DSH_BRIDGE", "dsh-bridge",
                   "~/.local/bin/dsh-bridge", "~/bin/dsh-bridge"),
            (env.get("SESSION_DNS_DSH_SOCKET") or "").strip() or (env.get("DSH_BRIDGE_SOCKET") or "").strip() or None,
            env.get("SESSION_DNS_AGY") or portable.which("agy"),
            None if env.get("SESSION_DNS_CODEX_SOCKET") else str(codex_home),
            env.get("SESSION_DNS_HOSTS"),
            env.get("SESSION_DNS_HERDR") or portable.which("herdr"),
            env.get("SESSION_DNS_ORCA") or portable.which("orca"),
            env.get("SESSION_DNS_SSH") or portable.which("ssh"),
            (env.get("SESSION_DNS_MARK_READ") or "").strip() != "0",
            claude=env.get("SESSION_DNS_CLAUDE") or portable.which("claude"),
        )
