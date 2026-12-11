"""Claude Code's own inbox: a Unix socket each session reads messages from other sessions on.

Claude Code exports the socket path to the session's processes as CLAUDE_CODE_MESSAGING_SOCKET. One JSON
line written to it reaches the session: a busy session reads it between tool calls, an idle one starts a
turn. Nothing is sent back. The interface is undocumented, so every failure counts as "cannot locate" and
the next host tries. Only the socket path is recorded; no other variable of that family is read.
"""

import json
import os
import socket
import stat

from . import Host

_TIMEOUT = 3


def _message(text):
    content = f'<cross-session-message from-name="session-dns">\n{text}\n</cross-session-message>'
    return json.dumps({"type": "user", "message": {"role": "user", "content": content},
                       "from": "session-dns"}) + "\n"


class ClaudeInboxHost(Host):
    name = "claude-inbox"
    ENV = {"socket": "CLAUDE_CODE_MESSAGING_SOCKET"}
    REQUIRED = ("socket",)
    # Only a Claude Code caller's socket is recorded.
    HARNESSES = ("claude",)

    def __init__(self, config=None):
        super().__init__(config)
        # Socket paths found by locate, by session. Receipts and logs carry only the file name.
        self._sockets = {}

    @classmethod
    def available(cls, config):
        return hasattr(socket, "AF_UNIX")

    def locate(self, native, recorded=None):
        path = (recorded or {}).get("socket")
        if native.harness != "claude" or not path:
            return None
        try:
            if not stat.S_ISSOCK(os.stat(path).st_mode):
                return None
        except OSError:
            return None
        self._sockets[str(native)] = path
        return {"host": self.name, "socket": os.path.basename(path)}

    def wake(self, native, text, where):
        path = self._sockets.get(str(native))
        if not path:
            return {"status": "failed", "unlocated": True, "reason": "The session's inbox was not located."}
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(_TIMEOUT)
        try:
            client.connect(path)
            client.sendall(_message(text).encode("utf-8"))
        except OSError as exc:
            # A closed session leaves a stale or missing socket. Forget it so later notices try other hosts.
            reason = "refused the connection" if isinstance(exc, ConnectionRefusedError) else \
                "is gone" if isinstance(exc, FileNotFoundError) else f"failed ({exc.__class__.__name__})"
            return {"status": "failed", "unlocated": True, "forget": True,
                    "reason": f"The Claude Code inbox {reason}."}
        finally:
            client.close()
        return {"status": "queued"}
