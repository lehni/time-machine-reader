"""Decide which paths of the snapshots make up the latest state, and which were deleted."""

import errno
import os
import stat
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Literal

from tmreader.readers import Snapshot


@dataclass
class Entry:
    section: Literal['latest', 'deleted']
    volume: str
    relpath: str
    source: Path
    snapshot: Snapshot
    # why the path, or the content of this folder, could not be read
    error: OSError | None = None


def walk(snapshots: Iterable[Snapshot], exclude: list[str]) -> Iterator[Entry]:
    """Yield the files, folders and symlinks to extract from snapshots given newest first.

    Everything in the newest snapshot holding a volume is `latest`, what only older ones hold is
    `deleted`, in its newest version. A path that became another kind of thing counts as deleted
    too. What is at or below a path that the newest snapshot cannot read is `latest`, taken from
    older ones. An entry has to be used before the next one is requested. Whatever cannot be read is
    yielded with its error, once for each snapshot it fails in. The relpath of a volume whose root
    folder fails is empty.
    """
    patterns = [_normalize(pattern).rstrip('/') for pattern in exclude]
    # the paths and their kinds that newer snapshots hold, per machine and volume
    newer: dict[tuple[str, str], set[tuple[str, int]]] = {}
    # what the newest snapshot of a volume cannot read
    unreadable: dict[tuple[str, str], set[str]] = {}
    for snapshot in snapshots:
        for volume, root in snapshot.volumes.items():
            key = snapshot.machine, volume
            is_newest = key not in newer
            unread = unreadable.setdefault(key, set())
            known = newer.setdefault(key, set())
            # only added afterwards, as two names of one snapshot may compare equal
            found = set()
            for relpath, source, kind, error in _scan(root, '', patterns):
                compared = _normalize(relpath)
                if not snapshot.case_sensitive:
                    compared = compared.lower()
                if error or (compared, kind) not in known:
                    is_latest = is_newest or any(PurePosixPath(compared).is_relative_to(path) for path in unread)
                    yield Entry('latest' if is_latest else 'deleted', volume, relpath, source, snapshot, error)
                if error and is_newest:
                    unread.add(compared)
                # a path that cannot be stat'ed has no kind, so an older readable copy still counts
                found.add((compared, kind))
            known |= found


def _normalize(path):
    return unicodedata.normalize('NFC', path)


def _scan(path, relpath, patterns, ancestors=()):
    """Yield `(relpath, path, kind, error)` for a path and everything below it, folders first."""
    names = []
    kind = error = None
    try:
        status = path.lstat()
        kind = stat.S_IFMT(status.st_mode)
        if stat.S_ISDIR(kind):
            identity = status.st_dev, status.st_ino
            # HFS+ links folders, so a damaged volume can hold one inside itself
            if identity in ancestors:
                raise OSError(errno.ELOOP, 'the folder contains itself', str(path))
            ancestors = *ancestors, identity
            names = sorted(os.listdir(path))
        elif not relpath:
            raise NotADirectoryError(errno.ENOTDIR, 'the volume is no folder', str(path))
    except OSError as exception:
        error = exception
    # the root folder of a volume is only of interest if it fails
    if relpath or error:
        yield relpath, path, kind, error
    for name in names:
        child = f'{relpath}/{name}' if relpath else name
        if not any(fnmatchcase(_normalize(child), pattern) for pattern in patterns):
            yield from _scan(path / name, child, patterns, ancestors)
