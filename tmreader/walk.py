"""Decide which paths of the snapshots make up the latest state, and which were deleted."""

import errno
import os
import stat
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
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
    `deleted`, in its newest version. An entry has to be used before the next one is requested.
    Whatever cannot be read is yielded with its error, once for each snapshot it fails in. The
    relpath of a volume whose root folder fails is empty.
    """
    patterns = [_normalize(pattern) for pattern in exclude]
    # what newer snapshots hold, per machine and volume
    newer: dict[tuple[str, str], set[str]] = {}
    for snapshot in snapshots:
        for volume, root in snapshot.volumes.items():
            key = snapshot.machine, volume
            section = 'deleted' if key in newer else 'latest'
            known = newer.setdefault(key, set())
            # only added afterwards, as two names of one snapshot may compare equal
            found = set()
            for relpath, source, error in _scan(root, '', patterns):
                compared = _normalize(relpath)
                if not snapshot.case_sensitive:
                    compared = compared.lower()
                if error or compared not in known:
                    yield Entry(section, volume, relpath, source, snapshot, error)
                found.add(compared)
            known |= found


def _normalize(path):
    return unicodedata.normalize('NFC', path)


def _scan(path, relpath, patterns, ancestors=()):
    """Yield `(relpath, path, error)` for a path and everything below it, folders first."""
    names = []
    error = None
    try:
        status = path.lstat()
        if stat.S_ISDIR(status.st_mode):
            identity = status.st_dev, status.st_ino
            # HFS+ links folders, so a damaged volume can hold one inside itself
            if identity in ancestors:
                raise OSError(errno.ELOOP, 'the folder contains itself', str(path))
            ancestors = *ancestors, identity
            names = sorted(os.listdir(path))
    except OSError as exception:
        error = exception
    # the root folder of a volume is only of interest if it fails
    if relpath or error:
        yield relpath, path, error
    for name in names:
        child = f'{relpath}/{name}' if relpath else name
        if not any(fnmatchcase(_normalize(child), pattern) for pattern in patterns):
            yield from _scan(path / name, child, patterns, ancestors)
