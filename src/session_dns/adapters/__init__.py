from .agy import AgyAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter, KimiAdapter
from .session_view import SessionView


def adapters_for(config):
    adapters = (CodexAdapter(config), AgyAdapter(config), DshAdapter(config), KimiAdapter())
    return {adapter.harness: adapter for adapter in adapters}


__all__ = ["SessionView", "adapters_for"]
