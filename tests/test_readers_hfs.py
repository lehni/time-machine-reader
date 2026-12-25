import hashlib
import json
import random
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from damaged_bundle import DamagedBundle, raises_io_error, served_bundle
from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.readers import NotTimeMachine, hfs_snapshot_ids, hfs_snapshots, mount_hfs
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
    dates = []
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            dates.append(snapshot.date)
            fork = snapshot.read_fork(snapshot.volumes['HD'] / 'dir/bigrsrc')
            assert len(fork) == 200 * 1024
            key = f'Backups.backupdb/Host/{snapshot.date}/HD/dir/bigrsrc/..namedfork/rsrc'
            assert digest(fork) == EXPECTED[BUNDLE][key]
    assert dates == [NEWER, OLDER]


# both are after a readable part, which must not be taken for the whole
@pytest.mark.parametrize('line', [b'\nline 30000 ', b'\nline 59999 '])
def test_unreadable_block_of_a_file_is_an_error(line):
    bundle = DamagedBundle(FIXTURES / BUNDLE, 'test-pass')
    bundle.make_unreadable(line)
    with served_bundle(bundle) as image, closing(hfs_snapshots(image)) as snapshots:
        plain = next(snapshots).volumes['HD'].parents[3] / 'plain'
        with raises_io_error():
            (plain / 'big.txt').read_bytes()
        assert (plain / 'small.txt').read_bytes() == b'hello compressed world\n' * 40


def test_unreadable_block_of_a_resource_fork_is_an_error():
    bundle = DamagedBundle(FIXTURES / BUNDLE, 'test-pass')
    bundle.make_unreadable(random.Random(2).randbytes(200 * 1024)[100000:100032])
    with served_bundle(bundle) as image, closing(hfs_snapshots(image)) as snapshots:
        snapshot = next(snapshots)
        with raises_io_error():
            snapshot.read_fork(snapshot.volumes['HD'] / 'dir/bigrsrc')


def test_file_without_resource_fork_has_an_empty_one():
    dates = []
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            dates.append(snapshot.date)
            assert snapshot.read_fork(snapshot.volumes['HD'] / 'dir/inside.txt') == b''
            with pytest.raises(FileNotFoundError):
                snapshot.read_fork(snapshot.volumes['HD'] / 'dir/absent')
    assert dates == [NEWER, OLDER]


@pytest.mark.parametrize('name', ['small.txt', 'inline.txt', 'big.txt'])
def test_compression_storage_is_not_a_resource_fork(name):
    dates = []
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            dates.append(snapshot.date)
            assert snapshot.read_fork(snapshot.volumes['HD'].parents[3] / 'comp/ditto' / name) == b''
    assert dates == [NEWER, OLDER]


@pytest.mark.parametrize('name', ['HD/dir', 'Latest'])
def test_directories_and_symlinks_have_no_resource_fork(name):
    dates = []
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            dates.append(snapshot.date)
            machine = snapshot.volumes['HD'].parents[1]
            path = machine / name if name == 'Latest' else machine / snapshot.date / name
            assert path.is_symlink() if name == 'Latest' else path.is_dir()
            assert snapshot.read_fork(path) == b''
    assert dates == [NEWER, OLDER]


def test_reads_an_inline_lzvn_file():
    dates = []
    with fixture_image() as image:
        for snapshot in hfs_snapshots(image):
            dates.append(snapshot.date)
            root = snapshot.volumes['HD'].parents[3]
            assert digest((root / 'comp/ditto/inline.txt').read_bytes()) == EXPECTED[BUNDLE]['comp/ditto/inline.txt']
    assert dates == [NEWER, OLDER]


def test_case_sensitive_volume():
    dates = []
    for snapshot in hfs_snapshots(FIXTURES / 'case-sensitive.dmg'):
        dates.append(snapshot.date)
        assert snapshot.case_sensitive
        assert (snapshot.volumes['HD'] / 'name').read_bytes() == b'lower\n'
        assert (snapshot.volumes['HD'] / 'Name').read_bytes() == b'upper\n'
    assert dates == [OLDER]


@pytest.mark.parametrize('read', [lambda image: next(hfs_snapshots(image)), hfs_snapshot_ids])
def test_volume_without_backups_is_rejected(read):
    with pytest.raises(NotTimeMachine):
        read(FIXTURES / 'lzvn.dmg')


@pytest.mark.parametrize('read', [lambda image: next(hfs_snapshots(image)), hfs_snapshot_ids])
def test_volume_without_a_complete_snapshot_is_rejected(tmp_path, read):
    # its only snapshot gets a name of the same length that marks it as incomplete
    data = (FIXTURES / 'case-sensitive.dmg').read_bytes()
    image = tmp_path / 'image'
    image.write_bytes(data.replace(OLDER.encode('utf-16-be'), '123456.inProgress'.encode('utf-16-be')))
    with mount_hfs(image) as root:
        assert [folder.name for folder in (root / 'Backups.backupdb/Host').iterdir()] == ['123456.inProgress']
    with pytest.raises(NotTimeMachine, match='complete'):
        read(image)


def test_mount_is_gone_after_the_last_snapshot():
    with fixture_image() as image:
        roots = [s.volumes['HD'].parents[3] for s in hfs_snapshots(image)]
        mounts = Path('/proc/mounts').read_text()
    assert not any(str(root) in mounts or root.exists() for root in roots)
