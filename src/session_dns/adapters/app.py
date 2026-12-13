from ..identity import APP
from .base import HarnessAdapter


class AppAdapter(HarnessAdapter):
    """The mailbox of an application (app:<name>), such as a desktop front-end that shows rooms.

    It is not a session: no harness, turn, transcript or front-end belongs to it. Mail to it is always stored
    and its application reads it with session-dns inbox or check, sending as --self app:<name>. Its probe is a
    constant answer, so looking at it costs no call.
    """

    harness = APP
    # Read by the service where it decides how mail is delivered: stored, never a notice or a turn.
    mailbox = True
    supports_probe = True
    REASON = "An application mailbox: its application reads it with session-dns inbox or check."
    # What spawn says when asked to create one.
    spawn_refusal = ("app is an application mailbox, not a harness: there is no session to create. An "
                     "application joins a room with session-dns join <room>/<alias> app:<name>.")

    def probe(self, native_id: str) -> dict:
        return {"state": "mailbox", "source": APP, "reason": self.REASON}
