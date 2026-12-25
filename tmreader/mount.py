"""Folders to mount file systems on."""

import logging
import os
import signal
import subprocess
import tempfile
from contextlib import contextmanager


@contextmanager
def mount_folder():
    """Yield the path of an empty folder, and unmount at the end what was mounted there."""
    folder = tempfile.mkdtemp()
    try:
        yield folder
    finally:
        with _signals_held():
            _unmount(folder)


def _unmount(folder):
    # lazy, so that it also works while a reader still holds a file open
    result = subprocess.run(['fusermount', '-u', '-z', folder], capture_output=True, encoding='utf-8', errors='replace')
    try:
        # tells whether something is mounted there, also if it does not respond any more
        os.rmdir(folder)
    except OSError as error:
        # not raised, as that would hide why the block ended
        logging.getLogger(__name__).error('could not unmount %s: %s', folder, result.stderr.strip() or error)


@contextmanager
def _signals_held():
    """Let what stops the program, also what it started, wait until the end of the block."""
    held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)
