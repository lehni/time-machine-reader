"""The list of what was extracted, which lets a rerun skip what is verified already."""

import fcntl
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


class IndexDamaged(Exception):
    pass


class DestinationInUse(Exception):
    pass


class Index:
    """The `index.jsonl` of a destination, which belongs to one list of snapshots.

    After a line with their ids, it has one for each entry. Of several about the same entry, the
    last one counts. No other run can use the destination until it is closed.
    """

    def __init__(self, dest: Path, snapshot_ids: list[str]):
        self._dest = Path(dest)
        # the size, time and output of the entries that are verified, and whether they have a sidecar
        self._verified = {}
        # for each output and sidecar, the entry verified there last, and its output, until another
        # copy is written there
        self._owners = {}
        # what waits for commit() or reject()
        self._pending = []
        self._dest.mkdir(parents=True, exist_ok=True)
        self._file = open(self._dest / NAME, 'a+b')
        try:
            self._lock()
            self._load({'snapshots': list(snapshot_ids)})
        except BaseException:
            self._file.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._file.close()

    def is_done(self, entry: Entry) -> bool:
        """Whether an entry is verified and did not change since, and its output is still there."""
        key = _entry_key(entry)
        if key not in self._verified:
            return False
        size, mtime, output, has_sidecar = self._verified[key]
        status = entry.source.lstat()
        if (_size(status), status.st_mtime_ns) != (size, mtime) or self._owners.get(path_key(output)) != (key, output):
            return False
        try:
            copy = (self._dest / output).lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        if has_sidecar and not os.path.lexists(sidecar_path(self._dest / output)):
            return False
        return (stat.S_IFMT(copy.st_mode), _size(copy)) == (stat.S_IFMT(status.st_mode), size)

    def is_output(self, path: Path) -> bool:
        """Whether a path is the verified copy of an entry, or its sidecar."""
        return path_key(path.relative_to(self._dest)) in self._owners

    def claim(self, entry: Entry, path: Path) -> bool:
        """Prepare for copying an entry to a path, unless the verified copy of another one is there.

        `reserve()` cannot tell, as it chooses other paths if an entry was unreadable in one of the
        runs. What the copy replaces is no longer verified and gives up its paths, even if the run
        stops before its result.
        """
        key = _entry_key(entry)
        written = [path_key(path.relative_to(self._dest)) for path in written_paths(entry, path)]
        owned = [self._owners[name] for name in written if name in self._owners]
        if any(owner != key and os.path.lexists(self._dest / output) for owner, output in owned):
            return False
        if owned or key in self._verified:
            replaced = {
                owner for owner, output in owned
                if owner != key and owner in self._verified and self._verified[owner][2] == output
            }
            displaced = Result('failed', reason='its output was gone, and another copy took the place')
            interrupted = Result('failed', reason='interrupted while its output was written again')
            self._write([
                *(_record(owner, None, displaced) for owner in replaced),
                _record(key, str(path.relative_to(self._dest)), interrupted, has_sidecar=len(written) > 1),
            ])
        return True

    def add(self, entry: Entry, out: Path | None, result: Result) -> Result:
        """Take the result of an entry, and its copy if there is one, for the next `commit()`.

        Returns the result, which is a failed one if the entry cannot be read any more.
        """
        mtime, has_sidecar = None, False
        if result.status == 'verified':
            try:
                sidecars = written_paths(entry, out)[1:]
                mtime, has_sidecar = entry.source.lstat().st_mtime_ns, any(map(os.path.lexists, sidecars))
            except OSError as error:
                result = Result('failed', reason=str(error))
        output = None if out is None else str(out.relative_to(self._dest))
        self._pending.append(_record(_entry_key(entry), output, result, mtime, has_sidecar))
        return result

    def commit(self) -> None:
        """Write the results added since the last time."""
        self._write(self._pending)
        self._pending = []

    def reject(self, reason: str) -> None:
        """Write the results added since the last time as failed."""
        failure = Result('failed', reason=reason)
        self._pending = [
            record if record['status'] == 'failed' else _record(_record_key(record), record['output'], failure)
            for record in self._pending
        ]
        self.commit()

    def _lock(self):
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DestinationInUse(f'another run is using {self._dest}') from error

    def _load(self, header):
        self._file.seek(0)
        end = 0
        for number, line in enumerate(self._file, 1):
            # the last run was interrupted while it wrote this one
            if not line.endswith(b'\n'):
                self._file.truncate(end)
                break
            try:
                record = json.loads(line)
                if number > 1:
                    self._remember(record)
            except (ValueError, KeyError, TypeError) as error:
                raise IndexDamaged(f'{self._dest / NAME}, line {number} is damaged') from error
            if number == 1 and record != header:
                raise SnapshotsChanged('the backup has other snapshots than this destination, choose a new one')
            end += len(line)
        if not end:
            self._write_lines([header])

    def _write(self, records):
        self._write_lines(records)
        for record in records:
            self._remember(record)

    def _write_lines(self, records):
        # pure ASCII, which also keeps names that are not valid UTF-8
        self._file.writelines(json.dumps(record).encode() + b'\n' for record in records)
        self._file.flush()

    def _remember(self, record):
        key, output = _record_key(record), record['output']
        written = [] if output is None else [path_key(output)]
        if record['sidecar']:
            written.append(path_key(sidecar_path(Path(output))))
        if record['status'] == 'verified':
            self._verified[key] = record['size'], record['mtime'], output, record['sidecar']
            self._owners.update(dict.fromkeys(written, (key, output)))
        else:
            self._verified.pop(key, None)
            for name in written:
                self._owners.pop(name, None)


def _size(status):
    # as in a result, only files have one
    return status.st_size if stat.S_ISREG(status.st_mode) else 0


def _entry_key(entry):
    """The snapshot, as in the list of ids, and the path in it."""
    snapshot = f'{entry.snapshot.machine}/{entry.snapshot.date}'
    return snapshot, f'{entry.volume}/{entry.relpath}' if entry.relpath else entry.volume


def _record_key(record):
    return record['snapshot'], record['original']


def _record(key, output, result, mtime=None, has_sidecar=False):
    snapshot, original = key
    return {
        'original': original,
        'output': output,
        'sidecar': has_sidecar,
        'snapshot': snapshot,
        'size': result.size,
        'mtime': mtime,
        'sha256': result.sha256,
        'status': result.status,
        'reason': result.reason,
    }
