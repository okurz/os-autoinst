# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Console interface and registry for the Python os-autoinst backend."""

from os_autoinst.console.base import Console
from os_autoinst.console.registry import ConsoleRegistry, register_console

__all__ = ["Console", "ConsoleRegistry", "register_console"]
