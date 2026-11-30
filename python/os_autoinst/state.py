# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Component state primitives."""


class ComponentState:
    """Represents the execution state of an engine component."""

    def __init__(self, name: str, status: str = "initial") -> None:
        """Initialize component state."""
        self.name: str = name
        self.status: str = status
        self.details: dict[str, object] = {}

    def update(self, status: str, **kwargs: object) -> None:
        """Update component status and details."""
        self.status = status
        self.details.update(kwargs)

    def is_running(self) -> bool:
        """Check if component is currently running."""
        return self.status == "running"
