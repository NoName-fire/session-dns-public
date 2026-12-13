from typing import Optional

from ..models import Error


class HarnessAdapter:
    harness = ""
    supports_probe = False
    supports_send = False
    supports_spawn = False
    # Whether mark_read can clear the harness's unread marker of a turn session-dns started.
    supports_mark_read = False
    # Whether turn_status can say how the turn that carries a delivered message ended.
    supports_turn_status = False
    # Whether queued(), queue_update() and queue_delete() can read and edit entries session-dns queued.
    supports_queue_edit = False

    def mark_read(self, native_id: str, ours) -> dict:
        return {"status": "unsupported", "reason": f"{self.harness} keeps no unread marker session-dns can clear."}

    def queued(self, native_id: str):
        return None

    def queue_update(self, native_id: str, queue_id: str, text: str) -> bool:
        return False

    def queue_delete(self, native_id: str, queue_id: str) -> bool:
        return False

    def probe(self, native_id: str) -> dict:
        return {
            "state": "unknown",
            "source": "session-view",
            "reason": f"{self.harness} exposes transcript metadata only.",
        }

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        raise Error("unsupported_spawn", f"{self.harness} does not support spawning sessions.")

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        raise Error("unsupported_send", f"{self.harness} does not support queued delivery.")
