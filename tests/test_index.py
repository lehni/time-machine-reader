import errno
import json
import os

import pytest

from tmreader.extract import extract_entry
from tmreader.index import Index, SnapshotsChanged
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
    index = Index(dest, IDS)
    taken = set()
    extracted = []
    for item in entries:
        found = extract_entry(item, dest, taken, index, second=None)
        if found:
            index.add(item, *found)
        extracted.append(found and (found[0] and found[0].name, found[1].status))
    return extracted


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
    index = Index(dest, IDS)
    assert index.is_done(item)
    index.add(item, dest / 'Host/latest/HD/file', Result(status))
    assert not index.is_done(item)
    assert not Index(dest, IDS).is_done(item)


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
    Index(dest, IDS).add(items[0], dest / 'Host/latest/HD/._file', Result('failed'))
    assert run(items, dest) == [('._file', 'verified'), None]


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
    _, result = extract_entry(item, dest, set(), Index(dest, IDS), Second())
    assert (result.status, result.size) == ('unverified', 4)
