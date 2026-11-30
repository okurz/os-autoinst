# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Logging primitives for os_autoinst."""

from typing import TextIO


def format_log_entry(msg: str, level: str = "info") -> str:
    """Format a log entry with log level."""
    return f"[{level}] {msg}"


def write_log(out: TextIO, msg: str, level: str = "info") -> None:
    """Write formatted log entry to target stream."""
    out.write(format_log_entry(msg, level) + "\n")
