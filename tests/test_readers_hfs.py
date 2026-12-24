import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.readers import NotTimeMachine, hfs_snapshot_ids, hfs_snapshots
from tmreader.unlock import Bundle

FIXTURES = Path(__file__).parent / 'fixtures'
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())
BUNDLE = 'hfs-aes256.sparsebundle'
NEWER, OLDER = '2026-02-01-000000', '2026-01-01-000000'


@contextmanager
def fixture_image():
    bundle = Bundle(FIXTURES / BUNDLE, 'test-pass')
    with serve(bundle, find_partition(bundle.read)) as image:
        yield image


def digest(data):
    return hashlib.sha256(data).hexdigest()


def files_below(folder):
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob('*') if path.is_file())


def test_yields_the_complete_snapshots_newest_first():
    with fixture_image() as image:
        found = [(s.fs, s.machine, s.date, list(s.volumes), s.case_sensitive, s.xattr_prefix) for s in hfs_snapshots(image)]
    assert found == [('hfs', 'Host', date, ['HD'], False, 'user.') for date in (NEWER, OLDER)]


def test_ids_are_in_the_order_of_the_snapshots():
    with fixture_image() as image:
        assert hfs_snapshot_ids(image) == [f'Host/{NEWER}', f'Host/{OLDER}']


def test_directory_hard_link_lists_the_same_files_in_both_snapshots():
    with fixture_image() as image:
        newer, older = (files_below(s.volumes['HD'] / 'dir') for s in hfs_snapshots(image))
    assert newer == older == ['bigrsrc', 'inside.txt']


def test_reads_a_resource_fork_over_64_kib():
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            fork = snapshot.read_fork(snapshot.volumes['HD'] / 'dir/bigrsrc')
            assert len(fork) == 200 * 1024
            key = f'Backups.backupdb/Host/{snapshot.date}/HD/dir/bigrsrc/..namedfork/rsrc'
            assert digest(fork) == EXPECTED[BUNDLE][key]


def test_file_without_resource_fork_has_an_empty_one():
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            assert snapshot.read_fork(snapshot.volumes['HD'] / 'dir/inside.txt') == b''
            with pytest.raises(FileNotFoundError):
                snapshot.read_fork(snapshot.volumes['HD'] / 'dir/absent')


def test_reads_an_inline_lzvn_file():
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            root = snapshot.volumes['HD'].parents[3]
            assert digest((root / 'comp/ditto/inline.txt').read_bytes()) == EXPECTED[BUNDLE]['comp/ditto/inline.txt']


def test_case_sensitive_volume():
    for snapshot in hfs_snapshots(FIXTURES / 'case-sensitive.dmg'):
        assert snapshot.case_sensitive
        assert (snapshot.volumes['HD'] / 'name').read_bytes() == b'lower\n'
        assert (snapshot.volumes['HD'] / 'Name').read_bytes() == b'upper\n'


@pytest.mark.parametrize('read', [lambda image: next(hfs_snapshots(image)), hfs_snapshot_ids])
def test_volume_without_backups_is_rejected(read):
    with pytest.raises(NotTimeMachine):
        read(FIXTURES / 'lzvn.dmg')


def test_mount_is_gone_after_the_last_snapshot():
    with fixture_image() as image:
        roots = [s.volumes['HD'].parents[3] for s in hfs_snapshots(image)]
        mounts = Path('/proc/mounts').read_text()
    assert not any(str(root) in mounts or root.exists() for root in roots)
