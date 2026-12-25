"""Extract the latest state of a backup, and what was deleted before, to a destination."""

from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

from tmreader.copy import copy_entry, reserve
from tmreader.image import serve
from tmreader.index import Index
from tmreader.partition import find_partition
from tmreader.readers import apfs_snapshot_ids, apfs_snapshots, hfs_snapshot_ids, hfs_snapshots
from tmreader.unlock import Bundle
from tmreader.verify import ApfsSecondReader, HfsSecondReader, Result, SecondReader, verify
from tmreader.walk import Entry, walk


class BackupChanged(Exception):
    pass


def extract(
    path: Path, dest: Path, password: str | None = None, exclude: Sequence[str] = ()
) -> Iterator[tuple[Entry, Result]]:
    """Copy and verify the entries of a sparsebundle, and yield the result of each.

    Those that an earlier run verified are skipped. Raises `BackupChanged` as soon as something
    writes to the backup, and records the entry that was read meanwhile as failed.
    """
    path, dest = Path(path), Path(dest)
    state = _bundle_state(path)
    bundle = Bundle(path, password)
    partition = find_partition(bundle.read)
    changed = BackupChanged('backup changed while reading')
    with serve(bundle, partition) as image, _open_backup(image, partition.kind, password) as (ids, snapshots, second):
        index = Index(dest, ids)
        taken = set()
        for entry in walk(snapshots, list(exclude)):
            extracted = extract_entry(entry, dest, taken, index, second)
            if not extracted:
                continue
            out, result = extracted
            if _bundle_state(path) != state:
                index.add(entry, out, Result('failed', reason=str(changed)))
                raise changed
            index.add(entry, out, result)
            yield entry, result
    # what was skipped or listed last
    if _bundle_state(path) != state:
        raise changed


def extract_entry(
    entry: Entry, dest: Path, taken: set[str], index: Index, second: SecondReader
) -> tuple[Path | None, Result] | None:
    """Copy and verify one entry, unless the index has it as done.

    Returns its copy, if there is one, and the result. `taken` is that of `reserve()`.
    """
    try:
        # also for what is done, so that the others get the same paths as before
        path = reserve(entry, dest, taken)
        if index.is_done(entry):
            return None
        if index.is_taken(entry, path):
            return None, Result('failed', reason=f'the verified copy of another original is in the way: {path}')
        copy_entry(entry, path)
    except OSError as error:
        return None, Result('failed', reason=str(error))
    return path, verify(entry, path, second)


@contextmanager
def _open_backup(image, kind, password):
    """Yield the snapshot ids, the snapshots and the second reader, which all need the image."""
    if kind == 'hfs':
        with HfsSecondReader(image) as second, closing(hfs_snapshots(image)) as snapshots:
            yield hfs_snapshot_ids(image), snapshots, second
    else:
        with closing(apfs_snapshots(image, password)) as snapshots:
            yield apfs_snapshot_ids(image), snapshots, ApfsSecondReader()


def _bundle_state(path):
    return [(path / name).stat().st_mtime_ns for name in ('bands', 'Info.plist')]
