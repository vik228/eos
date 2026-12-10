from __future__ import annotations


class CommsError(ValueError):
    """Base error for the comms KB. `key` is a dotted config or field path when known."""

    def __init__(self, message: str, key: str | None = None) -> None:
        super().__init__(message)
        self.key = key


class CommsConfigError(CommsError):
    """The comms config is invalid."""


class StoreError(CommsError):
    """The comms store cannot be opened, migrated or backed up."""
