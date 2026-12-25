"""Extract the latest state of a backup, and what was deleted before, to a destination."""

import os
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

from tmreader.copy import copy_entry, remove_leftovers, reserve
from tmreader.image import serve
from tmreader.index import Index
from tmreader.partition import find_partition
from tmreader.readers import apfs_snapshot_ids, apfs_snapshots, hfs_snapshot_ids, hfs_snapshots
from tmreader.unlock import Bundle, NotABundle
from tmreader.verify import ApfsSecondReader, HfsSecondReader, Result, SecondReader, verify
from tmreader.walk import Entry, walk


class BackupChanged(Exception):
    pass


def extract(
    path: Path, dest: Path, password: str | None = None, exclude: Sequence[str] = (), check_interval: float = 60
) -> Iterator[tuple[Entry, Result]]:
    """Copy and verify the entries of a sparsebundle, and yield the result of each.

    Those that an earlier run verified are skipped. Whether something wrote to the backup is checked
    at the end and every `check_interval` seconds, as it takes a look at every band. Only then the
    results since the last check are recorded and yielded, when their sources may be gone already.
    After a change they are recorded as failed, and `BackupChanged` is raised.
    """
    path, dest = Path(path), Path(dest)
    state = _bundle_state(path)
    if state is None:
        raise NotABundle(f'{path} is not a sparsebundle')
    bundle = Bundle(path, password)
    partition = find_partition(bundle.read)
    with (
        serve(bundle, partition) as image,
        _open_backup(image, partition.kind, password) as (ids, snapshots, second),
        Index(dest, ids) as index,
    ):
        remove_leftovers(dest, index.is_output)
        taken = set()
        results = []
        checked = time.monotonic()
        for entry in walk(snapshots, list(exclude)):
            extracted = extract_entry(entry, dest, taken, index, second)
            if extracted:
                results.append((entry, index.add(entry, *extracted)))
            if time.monotonic() - checked >= check_interval:
                _commit_unless_changed(index, path, state)
                yield from results
                results = []
                checked = time.monotonic()
        _commit_unless_changed(index, path, state)
        yield from results


def extract_entry(
    entry: Entry, dest: Path, taken: set[str], index: Index, second: SecondReader
) -> tuple[Path | None, Result] | None:
    """Copy and verify one entry, unless the index has it as done.

    Returns its copy, if there is one, and the result. `taken` is that of `reserve()`.
    """
    copy = None
    try:
        # also for what is done, so that the others get the same paths as before
        path = reserve(entry, dest, taken)
        if index.is_done(entry):
            return None
        if not index.claim(entry, path):
            return None, Result('failed', reason=f'the verified copy of another original is in the way: {path}')
        copy = copy_entry(entry, path)
        return copy, verify(entry, copy, second)
    except OSError as error:
        return copy, Result('failed', reason=str(error))
    except Exception as error:
        # whatever a library makes of one damaged entry must not end the run
        return copy, Result('failed', reason=repr(error))


@contextmanager
def _open_backup(image, kind, password):
    """Yield the snapshot ids, the snapshots and the second reader, which all need the image."""
    if kind == 'hfs':
        with HfsSecondReader(image) as second, closing(hfs_snapshots(image)) as snapshots:
            yield hfs_snapshot_ids(image), snapshots, second
    else:
        with closing(apfs_snapshots(image, password)) as snapshots:
            yield apfs_snapshot_ids(image), snapshots, ApfsSecondReader()


def _commit_unless_changed(index, path, state):
    if _bundle_state(path) != state:
        reason = 'backup changed while reading'
        index.reject(reason)
        raise BackupChanged(reason)
    index.commit()


def _bundle_state(path):
    """The sizes and times of what a backup writes to, or None if something is missing."""
    try:
        with os.scandir(path / 'bands') as bands:
            statuses = {band.name: band.stat() for band in bands}
        for name in ('bands', 'Info.plist'):
            statuses[f'/{name}'] = (path / name).stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return {name: (status.st_size, status.st_mtime_ns) for name, status in statuses.items()}
