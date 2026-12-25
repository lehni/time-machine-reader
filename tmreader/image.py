"""Serve one partition of a bundle as a read-only file, through FUSE."""

import errno
import multiprocessing
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from fuse import FUSE, FuseOSError, Operations

from tmreader.mount import mount_folder

NAME = 'partition'
# in seconds
MOUNT_TIMEOUT = 30


@contextmanager
def serve(bundle, partition):
    """Yield the path of a file holding only the partition, for as long as the block runs."""
    process = None
    try:
        with mount_folder() as mount:
            # forked, so that the child inherits the unlocked bundle
            process = multiprocessing.get_context('fork').Process(target=_mount, args=(bundle, partition, mount))
            process.start()
            _wait_until_mounted(process, mount)
            yield Path(mount, NAME)
    finally:
        # it ends by itself once unmounted
        if process:
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join()


def _wait_until_mounted(process, mount):
    deadline = time.monotonic() + MOUNT_TIMEOUT
    while not os.path.ismount(mount):
        if not process.is_alive():
            raise RuntimeError('could not mount the partition, is FUSE available?')
        if time.monotonic() > deadline:
            raise RuntimeError(f'the partition was not mounted within {MOUNT_TIMEOUT} seconds')
        time.sleep(0.01)


def _mount(bundle, partition, mount):
    # away from the terminal, as Ctrl-C must not end this before what reads the partition
    os.setsid()
    try:
        FUSE(_PartitionFile(bundle, partition), mount, foreground=True, nothreads=True, ro=True)
    except RuntimeError:
        # reported by the parent
        sys.exit(1)


class _PartitionFile(Operations):
    def __init__(self, bundle, partition):
        self._bundle = bundle
        self._partition = partition

    def getattr(self, path, fh=None):
        if path == '/':
            return {'st_mode': stat.S_IFDIR | 0o500, 'st_nlink': 2}
        if path == f'/{NAME}':
            return {'st_mode': stat.S_IFREG | 0o400, 'st_nlink': 1, 'st_size': self._partition.size}
        raise FuseOSError(errno.ENOENT)

    def readdir(self, path, fh):
        return ['.', '..', NAME]

    def read(self, path, size, offset, fh):
        size = max(0, min(size, self._partition.size - offset))
        return self._bundle.read(self._partition.offset + offset, size)
