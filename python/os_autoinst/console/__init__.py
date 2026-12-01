# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Console interface and registry for the Python os-autoinst backend."""

import os_autoinst.backend.errors  # ruff: ignore[unused-import]  # break the console/backend import cycle
from os_autoinst.console.base import Console
from os_autoinst.console.registry import ConsoleRegistry, register_console
from os_autoinst.console.serial_screen import SerialScreen
from os_autoinst.console.video_base import VideoBaseConsole
from os_autoinst.console.video_stream import VideoStreamConsole
from os_autoinst.console.virtio_terminal import VirtioTerminal

__all__ = [
    "Console",
    "ConsoleRegistry",
    "SerialScreen",
    "VideoBaseConsole",
    "VideoStreamConsole",
    "VirtioTerminal",
    "register_console",
]
