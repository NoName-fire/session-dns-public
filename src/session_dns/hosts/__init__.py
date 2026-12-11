"""Hosts show sessions to people, for example in a terminal multiplexer or a desktop app.

A host can find where a session is shown, wake it with a one-line notice, and annotate its display.
No real host is registered yet; tests register a fake one.
"""

from ..models import Error


class Host:
    name = ""

    def locate(self, native):
        """Return a dict describing where the session is shown, or None."""
        return None

    def wake(self, native, text):
        """Show one line to the session. Return {"status": "queued"|"failed"|"unknown"|"busy", ...}."""
        return {"status": "failed", "reason": f"{self.name or 'This host'} cannot wake sessions."}

    def annotate(self, native, tokens):
        """Best effort display metadata (dns, unread, parent). Never raises."""


# Host classes by name. Each is constructed with the Config.
HOSTS = {}
# Hosts used when SESSION_DNS_HOSTS is unset.
DEFAULT = ()


def enabled(config):
    """Return the selected host instances in order."""
    if config.hosts is None:
        names = list(DEFAULT)
    else:
        names = [name.strip() for name in config.hosts.split(",") if name.strip()]
    unknown = [name for name in names if name not in HOSTS]
    if unknown:
        raise Error("unknown_host", f"Unknown host in SESSION_DNS_HOSTS: {', '.join(unknown)}.",
                    hosts=unknown, available=sorted(HOSTS))
    return [HOSTS[name](config) for name in names]


__all__ = ["DEFAULT", "HOSTS", "Host", "enabled"]
