"""Kill the dedicated process groups started by ap."""
import os
import signal
import subprocess
from contextlib import suppress
def kill_group(pgid: int | None, proc: subprocess.Popen | None = None) -> None:
    """Kill the group, falling back to its child on ESRCH or EPERM. The caller reaps."""
    if pgid is not None and pgid > 1 and pgid != os.getpgrp():
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
            return
    if proc is not None:
        with suppress(ProcessLookupError, PermissionError):
            proc.kill()
