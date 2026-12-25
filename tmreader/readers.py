"""Read the backup snapshots of a partition through the FUSE file system that understands it."""

import errno
import os
import pty
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tmreader.mount import mount_folder
from tmreader.unlock import WrongPassword

XATTR_SLICE = 65536
APFS_VOLUME = re.compile(r'Volume (\d+) ')
APFS_NAME = re.compile(r'Name: +(.*?)(?: \(Case-(in)?sensitive\))?')
APFS_SNAPSHOT = re.compile(r" +(\d+) : 'com\.apple\.TimeMachine\.(.+)\.backup'")
# snapshots do not have these trees, and reading files does not need them
HARMLESS_WARNING = re.compile(r'WARNING: (extentref|snap meta) tree init failed')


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
    with mount_hfs(image) as root:
        for folder in _snapshot_folders(root):
            yield Snapshot(
                fs='hfs',
                machine=folder.parent.name,
                date=folder.name,
                volumes=_volume_folders(folder),
                case_sensitive=case_sensitive,
                xattr_prefix='user.',
                read_fork=read_hfs_fork,
            )


def hfs_snapshot_ids(image: Path) -> list[str]:
    """The `machine/date` of each snapshot, in the order of `hfs_snapshots()`."""
    with mount_hfs(image) as root:
        return [f'{folder.parent.name}/{folder.name}' for folder in _snapshot_folders(root)]


@contextmanager
def mount_hfs(image: Path):
    """Mount a volume, and yield its root folder."""
    with mount_folder() as mount:
        # returns once mounted, leaving hfsfuse running in the background; its ublio layer
        # would hide read errors and return wrong bytes
        result = subprocess.run(['hfsfuse', '-o', 'rsrc_ext=..rsrc,noublio', image, mount])
        if result.returncode:
            raise RuntimeError(f'hfsfuse failed with exit code {result.returncode}')
        yield Path(mount)


def _snapshot_folders(root):
    backups = root / 'Backups.backupdb'
    if not backups.is_dir():
        raise NotTimeMachine('the volume has no Backups.backupdb folder')
    folders = [
        folder
        for machine in backups.iterdir() if _is_folder(machine)
        for folder in machine.iterdir()
        if folder.name != 'Latest' and not folder.name.endswith('.inProgress') and _is_folder(folder)
    ]
    if not folders:
        raise NotTimeMachine('the volume has no complete Time Machine snapshot')
    return sorted(folders, key=lambda folder: (folder.name, folder.parent.name), reverse=True)


def _volume_folders(folder):
    """The volumes of a snapshot, also those that cannot be read, which `walk()` reports."""
    volumes = {}
    for path in sorted(folder.iterdir()):
        try:
            is_volume = _is_folder(path)
        except OSError:
            is_volume = True
        if is_volume:
            volumes[path.name] = path
    return volumes


def _is_folder(path):
    """Whether a path is a folder, or else a loose file or symlink.

    Anything else is an error, as skipping it would pass off an older snapshot as the latest.
    """
    kind = stat.S_IFMT(path.lstat().st_mode)
    if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
        raise OSError(errno.EIO, 'is no file, folder or symlink', str(path))
    return kind == stat.S_IFDIR


def is_compressed(path: Path, xattr_prefix: str) -> bool:
    return f'{xattr_prefix}com.apple.decmpfs' in os.listxattr(path, follow_symlinks=False)


def _may_have_fork(path, xattr_prefix):
    # the fork of a compressed file only stores its content
    return stat.S_ISREG(path.lstat().st_mode) and not is_compressed(path, xattr_prefix)


def read_hfs_fork(path: Path) -> bytes:
    # hfsfuse makes `..rsrc` a directory for anything but a regular file
    if not _may_have_fork(path, 'user.'):
        return b''
    try:
        return Path(f'{path}..rsrc').read_bytes()
    except FileNotFoundError:
        # hfsfuse has no such file for an empty fork
        return b''


@dataclass
class _ApfsBackup:
    volume: int
    snap: int
    machine: str
    date: str
    case_sensitive: bool


def apfs_snapshots(image: Path, password: str | None = None) -> Iterator[Snapshot]:
    """Yield the Time Machine snapshots of an APFS container, newest first.

    The password is that of an encrypted volume. The paths of a snapshot are valid until the next
    one is requested.
    """
    for backup in _apfs_backups(image):
        with mount_apfs(image, backup.snap, password, backup.volume) as root:
            yield Snapshot(
                fs='apfs',
                machine=backup.machine,
                date=backup.date,
                volumes=_volume_folders(root / f'{backup.date}.backup'),
                case_sensitive=backup.case_sensitive,
                xattr_prefix='',
                read_fork=read_apfs_fork,
            )


def apfs_snapshot_ids(image: Path) -> list[str]:
    """The `machine/date` of each snapshot, in the order of `apfs_snapshots()`."""
    return [f'{backup.machine}/{backup.date}' for backup in _apfs_backups(image)]


@contextmanager
def mount_apfs(image: Path, snap: int | None = None, password: str | None = None, volume: int = 0):
    """Mount a volume, or one of its snapshots, and yield its root folder."""
    options = ['-v', str(volume)]
    if snap is not None:
        options += ['-o', f'snap={snap}']
    with mount_folder() as mount:
        _run_apfs_fuse([*options, image, mount], password)
        yield Path(mount, 'root')


def read_apfs_fork(path: Path) -> bytes:
    name = 'com.apple.ResourceFork'
    if not _may_have_fork(path, '') or name not in os.listxattr(path):
        return b''
    return read_apfs_xattr(path, name)


def read_apfs_xattr(path: Path, name: str) -> bytes:
    """Read an attribute that can be longer than the 64 KiB that Linux allows."""
    # our patch to apfs-fuse adds the slices
    slices = [os.getxattr(path, f'{name}#0', follow_symlinks=False)]
    while len(slices[-1]) == XATTR_SLICE:
        slices.append(os.getxattr(path, f'{name}#{len(slices)}', follow_symlinks=False))
    return b''.join(slices)


def _apfs_backups(image):
    result = subprocess.run(['apfsutil', image], capture_output=True, encoding='utf-8')
    _check_apfs('apfsutil', result.returncode, result.stderr)
    backups = []
    volume = None
    for line in result.stdout.splitlines():
        if match := APFS_VOLUME.match(line):
            volume = int(match[1])
        elif match := APFS_NAME.fullmatch(line):
            machine = match[1].removeprefix('Backups of ')
            case_sensitive = match[2] is None
        elif match := APFS_SNAPSHOT.fullmatch(line):
            backups.append(_ApfsBackup(volume, int(match[1]), machine, match[2], case_sensitive))
    if volume is None:
        # apfsutil reports this as a success
        raise RuntimeError(f'apfsutil found no volume: {result.stdout.strip()}')
    if not backups:
        raise NotTimeMachine('the container has no Time Machine snapshots')
    return sorted(backups, key=lambda backup: (backup.date, backup.machine), reverse=True)


def _run_apfs_fuse(args, password):
    """Return once mounted, leaving apfs-fuse running in the background."""
    # it only asks for a password on a terminal, and arguments would be visible to other users
    terminal, stdin = pty.openpty()
    with open(terminal, 'wb', buffering=0) as keyboard, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(['apfs-fuse', *args], stdin=stdin, stdout=subprocess.PIPE, stderr=errors)
        finally:
            os.close(stdin)
        output = b''
        with process:
            while chunk := process.stdout.read1():
                output += chunk
                # what is typed before the prompt gets discarded
                if output.endswith(b'Enter Password: '):
                    keyboard.write(os.fsencode(password or '') + b'\n')
        if b'Wrong password!' in output:
            raise WrongPassword('the password does not unlock the volume')
        errors.seek(0)
        _check_apfs('apfs-fuse', process.returncode, errors.read().decode(errors='replace'))


def _check_apfs(program, returncode, errors):
    errors = [line for line in errors.splitlines() if line and not HARMLESS_WARNING.fullmatch(line)]
    if returncode or errors:
        raise RuntimeError('\n'.join([f'{program} failed with exit code {returncode}', *errors]))
