"""Find out which devices the machine has.

This runs in the container of the server, that has the devices of the machine in another
folder.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

MACHINE = Path("/host")


def find_devices(paths: list[str]) -> dict[str, str]:
    """Return the devices that there are, with the kind that the kernel gives them."""
    found = {path: _find_subsystem(MACHINE / path.lstrip("/")) for path in paths}
    return {path: subsystem for path, subsystem in found.items() if subsystem}


def _find_subsystem(path: Path) -> str | None:
    """Return the kind of a device, like `tty` or `block`, or nothing without it."""
    # A name like `/dev/serial/by-id/usb-1` is a relative link to the device itself
    try:
        status = path.stat()
    except OSError:
        return None
    if not (stat.S_ISCHR(status.st_mode) or stat.S_ISBLK(status.st_mode)):
        return None
    kind = "block" if stat.S_ISBLK(status.st_mode) else "char"
    number = f"{os.major(status.st_rdev)}:{os.minor(status.st_rdev)}"
    try:
        return Path(f"/sys/dev/{kind}/{number}/subsystem").readlink().name
    except OSError:
        # The kernel doesn't tell it for all of them
        return kind
