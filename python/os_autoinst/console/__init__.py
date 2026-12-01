# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Console interface and registry for the Python os-autoinst backend."""

from os_autoinst.console.base import Console
from os_autoinst.console.registry import ConsoleRegistry, register_console
from os_autoinst.console.serial_screen import SerialScreen

__all__ = ["Console", "ConsoleRegistry", "SerialScreen", "register_console"]
