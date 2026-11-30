# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Operating system helper primitives."""

import os
from pathlib import Path


def ensure_dir(path: Path | str) -> Path:
    """Ensure directory exists and return Path object."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def is_executable(path: Path | str) -> bool:
    """Check if given path exists and is executable."""
    return os.access(path, os.X_OK)
