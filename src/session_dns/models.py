from dataclasses import dataclass


class Error(Exception):
    """A user-actionable service error, suitable for a JSON API."""

    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class Native:
    harness: str
    native_id: str

    def __str__(self):
        return f"{self.harness}:{self.native_id}"
