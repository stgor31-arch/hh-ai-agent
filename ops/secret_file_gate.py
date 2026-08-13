"""Validate a mounted runtime secret without reading or printing its value."""

import os
from pathlib import Path
import stat
import sys


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: secret_file_gate <path>")
    path = Path(sys.argv[1])
    try:
        info = path.lstat()
    except OSError:
        raise SystemExit("secret file is unreadable")
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o400
    ):
        raise SystemExit(
            "secret file must be owned by the runtime user and mode 0400"
        )


if __name__ == "__main__":
    main()
