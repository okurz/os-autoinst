# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Runtime variables management."""

import json
from pathlib import Path


class Vars:
    """Storage for runtime configuration variables."""

    def __init__(self, initial: dict[str, object] | None = None) -> None:
        """Initialize variables dictionary."""
        self._data: dict[str, object] = dict(initial or {})

    def get(self, key: str, default: object = None) -> object:
        """Get variable by key."""
        return self._data.get(key, default)

    def set(self, key: str, value: object) -> None:
        """Set variable key and value."""
        self._data[key] = value

    def to_dict(self) -> dict[str, object]:
        """Return shallow copy of variables."""
        return dict(self._data)

    def save(self, path: Path | str) -> None:
        """Save variables as JSON file."""
        Path(path).write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | str) -> "Vars":
        """Load variables from JSON file."""
        data: dict[str, object] = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data)
