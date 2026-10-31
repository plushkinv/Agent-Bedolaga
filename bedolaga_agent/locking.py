"""Cross-process locks for short secret writes and admission/update hand-off."""
from __future__ import annotations

import os
from pathlib import Path

from bedolaga_agent.configuration import private_dir


class FileLock:
    def __init__(self, path: Path, *, shared: bool = False, blocking: bool = True):
        self.path, self.shared, self.blocking = path, shared, blocking
        self.stream = None

    def __enter__(self):
        private_dir(self.path.parent)
        self.stream = self.path.open("a+b")
        os.chmod(self.path, 0o600)
        try:
            if os.name == "posix":
                import fcntl
                flags = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
                fcntl.flock(self.stream, flags | (0 if self.blocking else fcntl.LOCK_NB))
            else:
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK, 1)
        except BaseException:
            self.stream.close()
            raise
        return self

    def __exit__(self, *args):
        if os.name == "posix":
            import fcntl
            fcntl.flock(self.stream, fcntl.LOCK_UN)
        else:
            import msvcrt
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
        self.stream.close()
