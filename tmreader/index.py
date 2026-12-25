"""The list of what was extracted, which lets a rerun skip what is verified already."""

import json
import os
import stat
from pathlib import Path

from tmreader.copy import path_key, sidecar_path, written_paths
from tmreader.verify import Result
from tmreader.walk import Entry

NAME = 'index.jsonl'


class SnapshotsChanged(Exception):
    pass


class Index:
    """The `index.jsonl` of a destination, which belongs to one list of snapshots.

    After a line with their ids, it has one for each entry. Of several about the same entry, the
    last one counts.
    """

    def __init__(self, dest: Path, snapshot_ids: list[str]):
        self._dest = Path(dest)
        # the size, time and output of the entries that are verified
        self._verified = {}
        # the entries that verified outputs and sidecars of earlier runs belong to, by path
        self._owners = {}
        self._dest.mkdir(parents=True, exist_ok=True)
        self._load({'snapshots': list(snapshot_ids)})

    def add(self, entry: Entry, out: Path | None, result: Result) -> None:
        """Record the result of an entry, and its copy if there is one."""
        snapshot, original = _entry_key(entry)
        record = {
            'original': original,
            'output': None if out is None else str(out.relative_to(self._dest)),
            'snapshot': snapshot,
            'size': result.size,
            # only needed for these, and others may be unreadable
            'mtime': entry.source.lstat().st_mtime_ns if result.status == 'verified' else None,
            'sha256': result.sha256,
            'status': result.status,
            'reason': result.reason,
        }
        with open(self._dest / NAME, 'ab') as file:
            file.write(_line(record))
        self._remember(record)

    def is_done(self, entry: Entry) -> bool:
        """Whether an entry is verified, did not change since, and still has its output."""
        key = _entry_key(entry)
        if key not in self._verified:
            return False
        size, mtime, output = self._verified[key]
        status = entry.source.lstat()
        # as in a result, only files have a size
        current_size = status.st_size if stat.S_ISREG(status.st_mode) else 0
        return (current_size, status.st_mtime_ns) == (size, mtime) and os.path.lexists(self._dest / output)

    def is_taken(self, entry: Entry, path: Path) -> bool:
        """Whether copying an entry to a path would replace what an earlier run verified for another one.

        `reserve()` cannot tell, as it chooses other paths if an entry was unreadable in one of the runs.
        """
        key = _entry_key(entry)
        paths = (path_key(written.relative_to(self._dest)) for written in written_paths(entry, path))
        return any(self._owners.get(path, key) != key for path in paths)

    def _load(self, header):
        # the last record with an output of each entry, as a failure without one leaves it in place
        copied = {}
        with open(self._dest / NAME, 'a+b') as file:
            file.seek(0)
            end = 0
            for line in file:
                # the last run was interrupted while it wrote this one
                if not line.endswith(b'\n'):
                    file.truncate(end)
                    break
                record = json.loads(line)
                if end:
                    self._remember(record)
                    if record['output'] is not None:
                        copied[_record_key(record)] = record['output'], record['status']
                elif record != header:
                    raise SnapshotsChanged('the backup has other snapshots than this destination, choose a new one')
                end += len(line)
            if not end:
                file.write(_line(header))
        self._protect(copied)

    def _remember(self, record):
        key = _record_key(record)
        if record['status'] == 'verified':
            self._verified[key] = record['size'], record['mtime'], record['output']
        else:
            self._verified.pop(key, None)

    def _protect(self, copied):
        outputs = {path_key(output) for output, _ in copied.values()}
        for key, (output, status) in copied.items():
            if status == 'verified' and os.path.lexists(self._dest / output):
                self._owners[path_key(output)] = key
                sidecar = sidecar_path(Path(output))
                # what is there can also be the output of a file with such a name
                if path_key(sidecar) not in outputs and os.path.lexists(self._dest / sidecar):
                    self._owners[path_key(sidecar)] = key


def _entry_key(entry):
    """The snapshot, as in the list of ids, and the path in it."""
    snapshot = f'{entry.snapshot.machine}/{entry.snapshot.date}'
    return snapshot, f'{entry.volume}/{entry.relpath}' if entry.relpath else entry.volume


def _record_key(record):
    return record['snapshot'], record['original']


def _line(record):
    # pure ASCII, which also keeps names that are not valid UTF-8
    return json.dumps(record).encode() + b'\n'
