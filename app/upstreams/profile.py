import os
from contextlib import contextmanager
from pathlib import Path

from ..errors import UpstreamError


@contextmanager
def profile_lease(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    # Never unlink this file. Processes must lock the same inode, including
    # after a crash. The OS automatically releases its lock on process exit.
    lock = directory / ".gateway.lock"
    with lock.open("a+b") as file:
        if lock.stat().st_size == 0:
            file.write(b"\x00")
            file.flush()
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpstreamError(503, "l1_profile_busy", "Browser profile is in use") from None
        yield
