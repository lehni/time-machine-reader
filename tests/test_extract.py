import hashlib
import json
import os
import shutil
from contextlib import closing
from pathlib import Path

import pytest

from tmreader import extract as extract_module
from tmreader.extract import BackupChanged, extract
from tmreader.index import SnapshotsChanged
from tmreader.unlock import NotABundle, WrongPassword
from tmreader.verify import verify
from tmreader.walk import walk

FIXTURES = Path(__file__).parent / 'fixtures'
BUNDLE = FIXTURES / 'hfs-aes256.sparsebundle'
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())[BUNDLE.name]
PASSWORD = 'test-pass'
INSIDE = 'Backups.backupdb/Host/2026-02-01-000000/HD/dir/inside.txt'
GONE = 'Backups.backupdb/Host/2026-01-01-000000/HD/gone.txt'

# a real backup of a virtual machine, too large to be committed
REAL = Path(__file__).parents[1] / 'fixtures-local/TM.sparsebundle'
needs_real_backup = pytest.mark.skipif(not REAL.exists(), reason='fixtures-local/TM.sparsebundle is absent')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def records(dest):
    return [json.loads(line) for line in (dest / 'index.jsonl').read_text().splitlines()[1:]]


def tree(folder):
    """Every path with what changes when it is written or replaced."""
    return {path: (path.lstat().st_ino, path.lstat().st_ctime_ns) for path in folder.rglob('*')}


@pytest.fixture
def dest(tmp_path):
    return tmp_path / 'dest'


@pytest.fixture
def bundle(tmp_path):
    return shutil.copytree(BUNDLE, tmp_path / 'backup.sparsebundle')


def test_extracts_and_verifies_what_is_latest_and_deleted(dest):
    found = {(entry.section, entry.relpath): result.status for entry, result in extract(BUNDLE, dest, PASSWORD)}
    assert found == {
        ('latest', 'dir'): 'verified',
        ('latest', 'dir/bigrsrc'): 'verified',
        ('latest', 'dir/inside.txt'): 'verified',
        ('deleted', 'gone.txt'): 'verified',
    }
    assert digest(dest / 'Host/latest/HD/dir/inside.txt') == EXPECTED[INSIDE]
    assert digest(dest / 'Host/deleted/HD/gone.txt') == EXPECTED[GONE]
    assert {record['original']: record['sha256'] for record in records(dest)}['HD/gone.txt'] == EXPECTED[GONE]


def test_rerun_copies_nothing(dest):
    assert len(list(extract(BUNDLE, dest, PASSWORD))) == 4
    before = tree(dest)
    assert list(extract(BUNDLE, dest, PASSWORD)) == []
    assert tree(dest) == before


def test_stopped_run_is_resumed_and_leaves_no_mount(dest):
    mounts = Path('/proc/mounts').read_text()
    with closing(extract(BUNDLE, dest, PASSWORD, check_interval=0)) as run:
        first, _ = next(run)
    assert Path('/proc/mounts').read_text() == mounts
    assert first.relpath not in [entry.relpath for entry, _ in extract(BUNDLE, dest, PASSWORD)]
    assert len(records(dest)) == 4


def test_leftovers_of_a_killed_run_are_removed(dest):
    list(extract(BUNDLE, dest, PASSWORD))
    folder = dest / 'Host/latest/HD/dir'
    before = folder.stat().st_mtime_ns
    (folder / '.tm-reader-abc').mkdir()
    (folder / '.tm-reader-abc/copy').touch()
    os.utime(folder, ns=(before, before))
    assert list(extract(BUNDLE, dest, PASSWORD)) == []
    assert not (folder / '.tm-reader-abc').exists()
    assert folder.stat().st_mtime_ns == before


def test_copy_that_is_named_like_a_leftover_stays(dest):
    list(extract(BUNDLE, dest, PASSWORD))
    folder = dest / 'Host/latest/HD/.tm-reader-abc'
    folder.mkdir()
    record = next(record for record in records(dest) if record['original'] == 'HD/dir')
    record.update(original='HD/.tm-reader-abc', output=str(folder.relative_to(dest)))
    with open(dest / 'index.jsonl', 'a') as file:
        file.write(json.dumps(record) + '\n')
    list(extract(BUNDLE, dest, PASSWORD))
    assert folder.exists()


@pytest.mark.parametrize('name, is_verified', [
    ('gone.txt', True),
    # what a leftover holds too
    ('copy', True),
    ('copy/gone.txt', True),
    ('gone.txt', False),
])
def test_copies_in_a_folder_named_like_a_leftover_stay(dest, name, is_verified):
    list(extract(BUNDLE, dest, PASSWORD))
    # not an entry itself, as the newest snapshot still holds the folder
    path = dest / 'Host/deleted/HD/.tm-reader-abc' / name
    path.parent.mkdir(parents=True)
    shutil.copy(dest / 'Host/deleted/HD/gone.txt', path)
    if is_verified:
        record = next(record for record in records(dest) if record['original'] == 'HD/gone.txt')
        record.update(original=f'HD/.tm-reader-abc/{name}', output=str(path.relative_to(dest)))
        with open(dest / 'index.jsonl', 'a') as file:
            file.write(json.dumps(record) + '\n')
    list(extract(BUNDLE, dest, PASSWORD))
    assert digest(path) == EXPECTED[GONE]


def test_symlink_named_like_a_leftover_stays(tmp_path, dest):
    list(extract(BUNDLE, dest, PASSWORD))
    link = dest / 'Host/latest/HD/.tm-reader-abc'
    (tmp_path / 'target').mkdir()
    link.symlink_to(tmp_path / 'target')
    assert list(extract(BUNDLE, dest, PASSWORD)) == []
    assert link.is_symlink()


def test_excluded_paths_are_not_extracted(dest):
    assert [entry.relpath for entry, _ in extract(BUNDLE, dest, PASSWORD, ['dir'])] == ['gone.txt']


def test_other_backup_needs_another_destination(dest):
    dest.mkdir()
    (dest / 'index.jsonl').write_text('{"snapshots": ["Host/1"]}\n')
    with pytest.raises(SnapshotsChanged):
        list(extract(BUNDLE, dest, PASSWORD))


def test_wrong_password_leaves_the_destination_alone(dest):
    with pytest.raises(WrongPassword):
        list(extract(BUNDLE, dest, 'wrong'))
    assert not dest.exists()


@pytest.mark.parametrize('step, output', [('copy_entry', None), ('verify', 'Host/latest/HD/dir/inside.txt')])
def test_unexpected_error_of_a_library_fails_only_its_entry(dest, monkeypatch, step, output):
    real = getattr(extract_module, step)

    # stands in for damage that a library does not expect, which cannot be made up
    def fail(entry, *args):
        if entry.source.name == 'inside.txt':
            raise RuntimeError('unexpected')
        return real(entry, *args)

    monkeypatch.setattr(extract_module, step, fail)
    found = {entry.relpath: result.status for entry, result in extract(BUNDLE, dest, PASSWORD)}
    assert found == {'dir': 'verified', 'dir/bigrsrc': 'verified', 'dir/inside.txt': 'failed', 'gone.txt': 'verified'}
    record, = (record for record in records(dest) if record['status'] == 'failed')
    assert (record['output'], record['reason']) == (output, "RuntimeError('unexpected')")


def rewrite_in_place(path):
    with open(path, 'r+b') as file:
        file.write(file.read(1))


@pytest.mark.parametrize('change', [
    lambda bundle: rewrite_in_place(bundle / 'bands/0'),
    lambda bundle: (bundle / 'bands/fff').touch(),
    lambda bundle: (bundle / 'bands/0').unlink(),
    lambda bundle: os.utime(bundle / 'bands'),
    lambda bundle: os.utime(bundle / 'Info.plist'),
])
def test_backup_changed_during_the_run_fails_the_entry_and_stops(bundle, dest, change):
    mounts = Path('/proc/mounts').read_text()
    with closing(extract(bundle, dest, PASSWORD, check_interval=0)) as run:
        next(run)
        change(bundle)
        with pytest.raises(BackupChanged, match='^backup changed while reading$'):
            next(run)
        assert Path('/proc/mounts').read_text() == mounts
    assert [(record['status'], record['reason']) for record in records(dest)] == [
        ('verified', ''),
        ('failed', 'backup changed while reading'),
    ]


def test_nothing_is_verified_that_was_read_since_the_last_check(bundle, dest, monkeypatch):
    def verify_and_change(entry, out, second):
        result = verify(entry, out, second)
        rewrite_in_place(bundle / 'bands/0')
        return result

    # the run gives no other chance to change the backup between two checks
    monkeypatch.setattr(extract_module, 'verify', verify_and_change)
    found = []
    with pytest.raises(BackupChanged):
        found.extend(extract(bundle, dest, PASSWORD))
    assert found == []
    assert [record['status'] for record in records(dest)] == ['failed'] * 4


def test_backup_changed_while_a_rerun_skips_everything_fails_the_run(bundle, dest, monkeypatch):
    list(extract(bundle, dest, PASSWORD))

    def walk_and_change(snapshots, exclude):
        yield from walk(snapshots, exclude)
        rewrite_in_place(bundle / 'bands/0')

    # as above
    monkeypatch.setattr(extract_module, 'walk', walk_and_change)
    with pytest.raises(BackupChanged):
        list(extract(bundle, dest, PASSWORD))


@pytest.mark.parametrize('name', ['absent', 'folder', 'file'])
def test_path_without_a_bundle_is_reported_as_such(tmp_path, dest, name):
    (tmp_path / 'folder').mkdir()
    (tmp_path / 'file').touch()
    with pytest.raises(NotABundle):
        list(extract(tmp_path / name, dest, PASSWORD))
    assert not dest.exists()


def test_bundle_without_bands_is_reported_as_such(bundle, dest):
    shutil.rmtree(bundle / 'bands')
    with pytest.raises(NotABundle):
        list(extract(bundle, dest, PASSWORD))


@needs_real_backup
def test_extracts_an_apfs_backup_and_copies_nothing_again(dest):
    # leaves little more than the synthetic files
    exclude = ['[!U]*', 'Users/*/Library*', 'Users/*/.*']
    found = {(entry.section, entry.source.name): result.status for entry, result in extract(REAL, dest, None, exclude)}
    assert found['latest', 'small.txt'] == found['deleted', 'gone.txt'] == 'verified'
    assert set(found.values()) == {'verified'}
    assert list(extract(REAL, dest, None, exclude)) == []
