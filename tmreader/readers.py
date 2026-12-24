"""Read the backup snapshots of a partition through the FUSE file system that understands it."""

import os
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


class NotTimeMachine(Exception):
    pass


@dataclass
class Snapshot:
    fs: Literal['hfs', 'apfs']
    machine: str
    date: str
    volumes: dict[str, Path]
    case_sensitive: bool
    # what the file system puts in front of the names of extended attributes
    xattr_prefix: str
    read_fork: Callable[[Path], bytes]


def hfs_snapshots(image: Path) -> Iterator[Snapshot]:
    """Yield the complete snapshots of an HFS+ volume, newest first.

    Their paths are valid until the next snapshot is requested.
    """
    with open(image, 'rb') as file:
        # the signature in the volume header
        file.seek(1024)
        case_sensitive = file.read(2) == b'HX'
    with _mounted_hfs(image) as root:
        for folder in _snapshot_folders(root):
            yield Snapshot(
                fs='hfs',
                machine=folder.parent.name,
                date=folder.name,
                volumes={volume.name: volume for volume in sorted(folder.iterdir()) if volume.is_dir()},
                case_sensitive=case_sensitive,
                xattr_prefix='user.',
                read_fork=_read_hfs_fork,
            )


def hfs_snapshot_ids(image: Path) -> list[str]:
    """The `machine/date` of each snapshot, in the order of `hfs_snapshots()`."""
    with _mounted_hfs(image) as root:
        return [f'{folder.parent.name}/{folder.name}' for folder in _snapshot_folders(root)]


@contextmanager
def _mounted_hfs(image):
    with tempfile.TemporaryDirectory() as mount:
        # returns once mounted, leaving hfsfuse running in the background
        subprocess.run(['hfsfuse', '-o', 'rsrc_ext=..rsrc', image, mount], check=True)
        try:
            yield Path(mount)
        finally:
            subprocess.run(['fusermount', '-u', '-z', mount], check=True)


def _snapshot_folders(root):
    backups = root / 'Backups.backupdb'
    if not backups.is_dir():
        raise NotTimeMachine('the volume has no Backups.backupdb folder')
    folders = [
        folder
        for machine in backups.iterdir() if machine.is_dir()
        for folder in machine.iterdir()
        if folder.is_dir() and folder.name != 'Latest' and not folder.name.endswith('.inProgress')
    ]
    return sorted(folders, key=lambda folder: (folder.name, folder.parent.name), reverse=True)


def _read_hfs_fork(path):
    # hfsfuse makes `..rsrc` a directory for anything but a regular file
    if not stat.S_ISREG(path.lstat().st_mode):
        return b''
    # the fork of a compressed file only stores its content
    if 'user.com.apple.decmpfs' in os.listxattr(path, follow_symlinks=False):
        return b''
    try:
        return Path(f'{path}..rsrc').read_bytes()
    except FileNotFoundError:
        # hfsfuse has no such file for an empty fork
        return b''
