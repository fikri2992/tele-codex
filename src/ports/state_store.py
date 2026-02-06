from __future__ import annotations

from typing import Any, Protocol


class StateStorePort(Protocol):
    def load(self) -> dict[str, Any]: ...
    def save(self, state: dict[str, Any]) -> None: ...
