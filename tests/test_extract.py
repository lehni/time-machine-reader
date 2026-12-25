import hashlib
import json
import os
import shutil
from contextlib import closing
from pathlib import Path

import pytest

from tmreader.extract import BackupChanged, extract
from tmreader.index import SnapshotsChanged
from tmreader.unlock import WrongPassword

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
    with closing(extract(BUNDLE, dest, PASSWORD)) as run:
        first, _ = next(run)
    assert Path('/proc/mounts').read_text() == mounts
    assert first.relpath not in [entry.relpath for entry, _ in extract(BUNDLE, dest, PASSWORD)]
    assert len(records(dest)) == 4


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


@pytest.mark.parametrize('name', ['bands', 'Info.plist'])
def test_backup_changed_during_the_run_fails_the_entry_and_stops(bundle, dest, name):
    mounts = Path('/proc/mounts').read_text()
    with closing(extract(bundle, dest, PASSWORD)) as run:
        next(run)
        os.utime(bundle / name)
        with pytest.raises(BackupChanged, match='^backup changed while reading$'):
            next(run)
        assert Path('/proc/mounts').read_text() == mounts
    assert [(record['status'], record['reason']) for record in records(dest)] == [
        ('verified', ''),
        ('failed', 'backup changed while reading'),
    ]


def test_backup_changed_after_the_last_entry_fails_the_run(bundle, dest):
    with closing(extract(bundle, dest, PASSWORD)) as run:
        for _ in range(4):
            next(run)
        os.utime(bundle / 'bands')
        with pytest.raises(BackupChanged):
            next(run)


@needs_real_backup
def test_extracts_an_apfs_backup_and_copies_nothing_again(dest):
    # leaves little more than the synthetic files
    exclude = ['[!U]*', 'Users/*/Library*', 'Users/*/.*']
    found = {(entry.section, entry.source.name): result.status for entry, result in extract(REAL, dest, None, exclude)}
    assert found['latest', 'small.txt'] == found['deleted', 'gone.txt'] == 'verified'
    assert set(found.values()) == {'verified'}
    assert list(extract(REAL, dest, None, exclude)) == []
