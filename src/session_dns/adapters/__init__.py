from .agy import AgyAdapter
from .app import AppAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter, KimiAdapter
from .session_view import SessionView


def adapters_for(config):
    adapters = (CodexAdapter(config), AgyAdapter(config), DshAdapter(config), KimiAdapter(),
                ClaudeAdapter(config), AppAdapter())
    return {adapter.harness: adapter for adapter in adapters}


__all__ = ["SessionView", "adapters_for"]
