# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""IPC helpers for NDJSON messages."""

import json
from collections.abc import Mapping


def encode_message(msg: Mapping[str, object]) -> str:
    """Encode a message dict to single-line JSON string."""
    return json.dumps(msg, sort_keys=True)


def decode_message(line: str) -> dict[str, object]:
    """Decode a single-line JSON string into a dict."""
    res: dict[str, object] = json.loads(line)
    return res
