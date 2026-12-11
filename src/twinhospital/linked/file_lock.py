"""Blocking acquisition for shared filesystems that may return EAGAIN."""

import fcntl
import time


def acquire_exclusive(file):
    delay = 0.05
    while True:
        try:
            fcntl.flock(file, fcntl.LOCK_EX)
            return
        except BlockingIOError:
            time.sleep(delay)
            delay = min(0.5, delay * 2)
