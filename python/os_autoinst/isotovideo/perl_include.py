# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Keep the Perl side of the Python autotest on the same module paths."""

import os
from pathlib import Path

from os_autoinst import log
from os_autoinst import vars as runtime_vars

INCLUDE_VARIABLE = "OS_AUTOINST_PERL_INCLUDE"


def extend_perl5lib(clone: str | Path) -> str:
    """Publish a wheel clone's lib directory to PERL5LIB and the job variables.

    The job variable is what reaches the Perl host of the autotest child, which
    loads vars.json instead of inheriting the environment of the runner.
    """
    entry = str(Path(clone, "lib").resolve())
    entries = [path for path in os.environ.get("PERL5LIB", "").split(os.pathsep) if path and path != entry]
    os.environ["PERL5LIB"] = os.pathsep.join([entry, *entries])
    runtime_vars.set_var(INCLUDE_VARIABLE, os.environ["PERL5LIB"])
    log.diag(f"Wheel Perl include path: {os.environ['PERL5LIB']}")
    return entry
