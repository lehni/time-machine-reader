import errno
import json
import os
from dataclasses import replace

import pytest

from tmreader import extract as extract_module
from tmreader.copy import copy_entry
from tmreader.extract import extract_entry
from tmreader.index import DestinationInUse, Index, IndexDamaged, SnapshotsChanged
from tmreader.readers import Snapshot
from tmreader.verify import Result
from tmreader.walk import Entry

IDS = ['Host/2', 'Host/1']


def entry(source, relpath=None, error=None):
    snapshot = Snapshot('hfs', 'Host', '2', {}, True, 'user.', lambda path: b'')
    return Entry('latest', 'HD', relpath or source.name, source, snapshot, error)


def unreadable(item):
    return entry(item.source, item.relpath, OSError(errno.EIO, 'unreadable'))


def run(entries, dest):
    """Extract the entries like a new run of the tool, and return the output name and status of each."""
    taken = set()
    extracted = []
    with Index(dest, IDS) as index:
        for item in entries:
            found = extract_entry(item, dest, taken, index, second=None)
            if found:
                index.add(item, *found)
            extracted.append(found and (found[0] and found[0].name, found[1].status))
        index.commit()
    return extracted


def add(item, out, result, dest):
    with Index(dest, IDS) as index:
        index.add(item, out, result)
        index.commit()


def is_done(item, dest):
    with Index(dest, IDS) as index:
        return index.is_done(item)


def records(dest):
    return [json.loads(line) for line in (dest / 'index.jsonl').read_text().splitlines()[1:]]


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'source'
    path.mkdir()
    return path


@pytest.fixture
def dest(tmp_path):
    return tmp_path / 'dest'


@pytest.fixture
def make(source):
    def make(name, content=b'data', xattr=None):
        path = source / name
        path.write_bytes(content)
        if xattr:
            os.setxattr(path, 'user.note', xattr)
        return entry(path)
    return make


def test_index_starts_with_the_snapshots_and_describes_each_entry(make, dest):
    item = make('file')
    os.utime(item.source, ns=(1, 1_000_000_123))
    run([item], dest)
    header, record = (dest / 'index.jsonl').read_text().splitlines()
    assert json.loads(header) == {'snapshots': IDS}
    assert json.loads(record) == {
        'original': 'HD/file',
        'output': 'Host/latest/HD/file',
        'sidecar': False,
        'snapshot': 'Host/2',
        'size': 4,
        'mtime': 1_000_000_123,
        'sha256': '3a6eb0790f39ac87c94f3856b2dd2c5d110e6811602261a9a923d3bb23adc8b7',
        'status': 'verified',
        'reason': '',
    }


def test_rerun_skips_verified_files_folders_and_symlinks(make, source, dest):
    (source / 'dir').mkdir()
    (source / 'link').symlink_to('nowhere')
    items = [entry(source / 'dir'), make('file'), entry(source / 'link')]
    assert run(items, dest) == [('dir', 'verified'), ('file', 'verified'), ('link', 'verified')]
    assert run(items, dest) == [None, None, None]
    assert len(records(dest)) == 3


@pytest.mark.parametrize('content, mtime', [(b'longer', 5), (b'data', 6)])
def test_changed_original_is_extracted_again(make, dest, content, mtime):
    item = make('file')
    os.utime(item.source, ns=(5, 5))
    run([item], dest)
    item.source.write_bytes(content)
    os.utime(item.source, ns=(mtime, mtime))
    assert run([item], dest) == [('file', 'verified')]
    out = dest / 'Host/latest/HD/file'
    assert (out.read_bytes(), out.stat().st_mtime_ns) == (content, mtime)


def test_absent_output_is_extracted_again(make, dest):
    item = make('file')
    run([item], dest)
    (dest / 'Host/latest/HD/file').unlink()
    assert run([item], dest) == [('file', 'verified')]


@pytest.mark.parametrize('status', ['failed', 'unverified'])
def test_only_verified_entries_are_done(make, dest, status):
    item = make('file')
    run([item], dest)
    assert is_done(item, dest)
    add(item, dest / 'Host/latest/HD/file', Result(status), dest)
    assert not is_done(item, dest)


def test_replaced_or_shortened_output_is_not_done(make, dest):
    item = make('file')
    out = dest / 'Host/latest/HD/file'
    run([item], dest)
    out.write_bytes(b'dat')
    assert not is_done(item, dest)
    out.unlink()
    out.symlink_to('data')
    assert not is_done(item, dest)


def test_absent_sidecar_is_not_done_and_written_again(make, dest):
    item = make('file', xattr=b'value')
    run([item], dest)
    sidecar = dest / 'Host/latest/HD/._file'
    before = sidecar.read_bytes()
    sidecar.unlink()
    assert run([item], dest) == [('file', 'verified')]
    assert sidecar.read_bytes() == before
    assert run([item], dest) == [None]


def test_folder_replaced_by_an_empty_file_is_not_done(source, dest):
    (source / 'dir').mkdir()
    item = entry(source / 'dir')
    run([item], dest)
    out = dest / 'Host/latest/HD/dir'
    out.rmdir()
    out.touch()
    assert not is_done(item, dest)


def test_interrupted_second_copy_is_not_done(make, dest, monkeypatch):
    item = make('file')
    run([item], dest)
    (dest / 'Host/latest/HD/file').unlink()

    def copy_and_stop(entry, path):
        copy_entry(entry, path)
        raise KeyboardInterrupt

    # nothing else stops a run at exactly this point
    monkeypatch.setattr(extract_module, 'copy_entry', copy_and_stop)
    with pytest.raises(KeyboardInterrupt):
        run([item], dest)
    assert (dest / 'Host/latest/HD/file').exists()
    assert not is_done(item, dest)


def test_results_that_are_not_committed_are_not_done(make, dest):
    item = make('file')
    with Index(dest, IDS) as index:
        index.add(item, *extract_entry(item, dest, set(), index, second=None))
    assert not is_done(item, dest)


def test_rejected_results_are_failed(make, source, dest):
    items = [make('file'), unreadable(entry(source / 'absent'))]
    with Index(dest, IDS) as index:
        for item in items:
            index.add(item, *extract_entry(item, dest, set(), index, second=None))
        index.reject('changed')
    assert [(record['status'], record['reason'], record['sha256']) for record in records(dest)] == [
        ('failed', 'changed', ''),
        ('failed', '[Errno 5] unreadable', ''),
    ]


def test_source_that_gets_unreadable_after_verifying_fails_only_its_entry(make, dest):
    items = [make('a'), make('b')]
    with Index(dest, IDS) as index:
        for item in items:
            out, result = extract_entry(item, dest, set(), index, second=None)
            if item is items[0]:
                item.source.unlink()
            assert index.add(item, out, result).status == ('failed' if item is items[0] else 'verified')
        index.commit()
    assert [record['status'] for record in records(dest)] == ['failed', 'verified']


def test_only_one_run_can_use_a_destination(dest):
    with Index(dest, IDS):
        with pytest.raises(DestinationInUse):
            Index(dest, IDS)
    Index(dest, IDS).close()


@pytest.mark.parametrize('line', ['{"original": "HD/fi', '{}', '[]', '\0\0\0'])
def test_damaged_line_is_reported_with_its_place(make, dest, line):
    run([make('file')], dest)
    path = dest / 'index.jsonl'
    path.write_text(path.read_text() + f'{line}\n')
    before = path.read_bytes()
    with pytest.raises(IndexDamaged, match=r'index\.jsonl, line 3'):
        Index(dest, IDS)
    assert path.read_bytes() == before


def test_entry_with_an_error_is_failed_without_touching_the_source(source, dest):
    # there is nothing at the path, which any access would report instead
    assert run([unreadable(entry(source / 'absent'))], dest) == [(None, 'failed')]
    record, = records(dest)
    assert (record['output'], record['mtime'], record['status']) == (None, None, 'failed')
    assert record['reason'] == '[Errno 5] unreadable'


def test_failed_copy_has_no_output(make, dest):
    item = make('file')
    (dest / 'Host/latest/HD/file').mkdir(parents=True)
    assert run([item], dest) == [(None, 'failed')]


@pytest.mark.parametrize('name', [
    'with\ttab',
    'with\nnewline',
    f'a{chr(0x308)} {chr(0x2028)} "',
    os.fsdecode(b'not utf-8 \xff'),
])
def test_awkward_names_round_trip(make, dest, name):
    item = make(name)
    run([item], dest)
    record, = records(dest)
    assert (record['original'], record['output']) == (f'HD/{name}', f'Host/latest/HD/{name}')
    assert run([item], dest) == [None]


@pytest.mark.parametrize('ids', [['Host/3', *IDS], IDS[:1], IDS[::-1]])
def test_other_snapshots_are_refused_and_leave_the_index_alone(make, dest, ids):
    run([make('file')], dest)
    before = (dest / 'index.jsonl').read_bytes()
    with pytest.raises(SnapshotsChanged):
        Index(dest, ids)
    assert (dest / 'index.jsonl').read_bytes() == before


def test_truncated_last_line_is_ignored_and_replaced(make, dest):
    items = [make('a'), make('b')]
    run(items, dest)
    path = dest / 'index.jsonl'
    whole = path.read_bytes()
    path.write_bytes(whole[:-10])
    assert run(items, dest) == [None, ('b', 'verified')]
    assert path.read_bytes() == whole


def test_truncated_header_starts_the_index_again(make, dest):
    item = make('file')
    run([item], dest)
    path = dest / 'index.jsonl'
    whole = path.read_bytes()
    path.write_bytes(whole[:5])
    assert run([item], dest) == [('file', 'verified')]
    assert path.read_bytes() == whole


# When an entry could not be read in one of the runs, the others get different paths than before.

def test_copy_never_replaces_the_verified_output_of_another_file(make, dest):
    upper, lower = make('File', b'upper'), make('file', b'lower')
    assert run([unreadable(upper), lower], dest) == [(None, 'failed'), ('file', 'verified')]
    # a destination could take the two names for the same
    assert run([upper, lower], dest) == [(None, 'failed'), None]
    assert (dest / 'Host/latest/HD/file').read_bytes() == b'lower'
    assert not (dest / 'Host/latest/HD/File').exists()
    assert 'verified copy' in records(dest)[-1]['reason']


def test_output_stays_protected_while_its_original_is_unreadable(make, dest):
    upper, lower = make('File', b'upper'), make('file', b'lower')
    run([upper, unreadable(lower)], dest)
    for _ in range(2):
        assert run([unreadable(upper), lower], dest) == [(None, 'failed')] * 2
    assert (dest / 'Host/latest/HD/File').read_bytes() == b'upper'
    # once both can be read, each gets its own path
    (upper_name, _), (lower_name, _) = run([upper, lower], dest)
    assert upper_name == 'File' and lower_name.startswith('file~')


def test_copy_never_replaces_the_sidecar_of_a_verified_output(make, dest):
    other, file = make('._file', b'a file of its own'), make('file', xattr=b'value')
    run([unreadable(other), file], dest)
    before = (dest / 'Host/latest/HD/._file').read_bytes()
    assert run([other, file], dest) == [(None, 'failed'), None]
    assert (dest / 'Host/latest/HD/._file').read_bytes() == before


def test_sidecar_never_replaces_a_verified_output(make, dest):
    other, file = make('._file', b'a file of its own'), make('file', xattr=b'value')
    run([other, unreadable(file)], dest)
    assert run([unreadable(other), file], dest) == [(None, 'failed')] * 2
    assert (dest / 'Host/latest/HD/._file').read_bytes() == b'a file of its own'


def test_folder_never_takes_the_place_of_another_one(source, dest):
    for name in ('Dir', 'dir'):
        (source / name).mkdir()
    upper, lower = entry(source / 'Dir'), entry(source / 'dir')
    run([unreadable(upper), lower], dest)
    assert run([upper, lower], dest) == [(None, 'failed'), None]


def test_file_named_like_a_sidecar_can_be_extracted_again(make, dest):
    items = [make('._file'), make('file')]
    assert run(items, dest) == [('._file', 'verified'), ('file', 'verified')]
    (dest / 'Host/latest/HD/._file').unlink()
    assert run(items, dest) == [('._file', 'verified'), None]
    (dest / 'Host/latest/HD/file').unlink()
    assert run(items, dest) == [None, ('file', 'verified')]
    # also after its copy was found to be wrong
    add(items[0], dest / 'Host/latest/HD/._file', Result('failed'), dest)
    assert run(items, dest) == [('._file', 'verified'), None]


def test_sidecar_stays_protected_where_another_copy_failed_before(make, dest):
    other, file = make('._file', b'a file of its own'), make('file', xattr=b'value')
    sidecar = dest / 'Host/latest/HD/._file'
    add(other, sidecar, Result('failed'), dest)
    assert run([unreadable(other), file], dest) == [(None, 'failed'), ('file', 'verified')]
    before = sidecar.read_bytes()
    assert run([other, file], dest) == [(None, 'failed'), None]
    assert sidecar.read_bytes() == before


def older(item):
    """The entry of the same path and size in an older snapshot."""
    snapshot = replace(item.snapshot, date='1')
    return replace(item, snapshot=snapshot)


def test_output_that_another_entry_wrote_later_is_not_done(make, dest):
    item = make('file')
    out = dest / 'Host/latest/HD/file'
    run([item], dest)
    assert is_done(item, dest)
    add(older(item), out, Result('verified', 4), dest)
    assert not is_done(item, dest)
    assert is_done(older(item), dest)


def test_interrupted_copy_to_an_absent_output_of_another_entry_leaves_neither_done(make, dest):
    item = make('file')
    out = dest / 'Host/latest/HD/file'
    run([item], dest)
    out.unlink()
    with Index(dest, IDS) as index:
        assert index.claim(older(item), out)
        copy_entry(older(item), out)
    assert not is_done(item, dest)
    assert not is_done(older(item), dest)


@pytest.mark.parametrize('is_copied', [True, False])
def test_path_is_released_by_the_copy_that_displaces_its_owner(make, dest, is_copied):
    item = make('file')
    out = dest / 'Host/latest/HD/file'
    run([item], dest)
    out.unlink()
    with Index(dest, IDS) as index:
        assert index.claim(older(item), out)
        if is_copied:
            copy_entry(older(item), out)
        else:
            index.add(older(item), None, Result('failed'))
            index.commit()
    out.touch()
    # neither is refused, whichever comes first in a later run
    for retried in (older(item), item):
        with Index(dest, IDS) as index:
            assert index.claim(retried, out)


def test_displaced_owner_that_is_verified_elsewhere_stays_done(make, dest):
    item = make('file')
    out = dest / 'Host/latest/HD/file'
    elsewhere = out.with_name('file~1')
    run([item], dest)
    out.rename(elsewhere)
    add(item, elsewhere, Result('verified', 4), dest)
    with Index(dest, IDS) as index:
        assert index.claim(older(item), out)
        copy_entry(older(item), out)
    with Index(dest, IDS) as index:
        assert index.claim(older(item), out)
        assert index.is_done(item)


def test_skipped_entries_keep_their_path_reserved(make, dest):
    upper, lower = make('File', b'upper'), make('file', b'lower')
    (_, _), (name, _) = run([upper, lower], dest)
    (dest / 'Host/latest/HD' / name).unlink()
    assert run([upper, lower], dest) == [None, (name, 'verified')]


def test_unknown_compression_is_not_reported_as_verified(make, dest):
    class Second:
        """Knows no type of compression, as the real ones do not know what Apple adds later."""

        def read(self, entry):
            return None

        def read_fork(self, entry):
            return None

    item = make('file')
    os.setxattr(item.source, 'user.com.apple.decmpfs', b'fpmc' + (99).to_bytes(4, 'little') + (4).to_bytes(8, 'little'))
    with Index(dest, IDS) as index:
        _, result = extract_entry(item, dest, set(), index, Second())
    assert (result.status, result.size) == ('unverified', 4)
