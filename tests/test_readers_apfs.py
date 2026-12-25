import errno
import hashlib
import json
import os
import random
from contextlib import contextmanager
from pathlib import Path

import pytest

from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.readers import NotTimeMachine, apfs_snapshot_ids, apfs_snapshots, mount_apfs, read_apfs_fork
from tmreader.unlock import Bundle, WrongPassword

FIXTURES = Path(__file__).parent / 'fixtures'
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())
GENERATED = 'apfs-aes256.sparsebundle'
ENCRYPTED_VOLUME = 'apfs-encrypted-volume.sparsebundle'
RSRC = '/..namedfork/rsrc'
BLOCK = 4096

# a real backup of a virtual machine, too large to be committed
REAL = Path(__file__).parents[1] / 'fixtures-local/TM.sparsebundle'
MACHINE = 'test\N{RIGHT SINGLE QUOTATION MARK}s Virtual Machine'
NEWER, OLDER = '2026-12-24-235834', '2026-12-24-235808'
needs_real_backup = pytest.mark.skipif(not REAL.exists(), reason='fixtures-local/TM.sparsebundle is absent')


class DamagedBundle(Bundle):
    """Stands in for a failing disk, which a bundle on a healthy one cannot provide."""

    def __init__(self, path, password=None):
        super().__init__(path, password)
        self.unreadable = set()
        self.replaced = {}

    def read(self, offset, length):
        if any(offset < start + BLOCK and start < offset + length for start in self.unreadable):
            raise OSError(errno.EIO, 'unreadable block')
        data = bytearray(super().read(offset, length))
        for position, value in self.replaced.items():
            if offset <= position < offset + len(data):
                data[position - offset] = value
        return bytes(data)

    def find(self, content):
        """The offsets of all places that hold the content."""
        data = super().read(0, self.size)
        offsets = []
        offset = data.find(content)
        while offset >= 0:
            offsets.append(offset)
            offset = data.find(content, offset + 1)
        assert offsets
        return offsets

    def make_unreadable(self, content):
        self.unreadable = {offset - offset % BLOCK for offset in self.find(content)}


@contextmanager
def served(path, password=None):
    with served_bundle(Bundle(path, password)) as image:
        yield image


@contextmanager
def served_bundle(bundle):
    with serve(bundle, find_partition(bundle.read)) as image:
        yield image


@contextmanager
def damaged_volume(bundle):
    with served_bundle(bundle) as image, mount_apfs(image) as root:
        yield root


def raises_io_error():
    return pytest.raises(OSError, match=rf'\[Errno {errno.EIO}\]')


@contextmanager
def generated_volume():
    with served(FIXTURES / GENERATED, 'test-pass') as image, mount_apfs(image) as root:
        yield root


def digest(data):
    return hashlib.sha256(data).hexdigest()


def synthetic(snapshot):
    return snapshot.volumes['Data'] / 'Users/test/Documents/synthetic'


@needs_real_backup
def test_yields_the_snapshots_newest_first():
    with served(REAL) as image:
        found = [(s.fs, s.machine, s.date, list(s.volumes), s.case_sensitive, s.xattr_prefix) for s in apfs_snapshots(image)]
    assert found == [('apfs', MACHINE, date, ['Data'], True, '') for date in (NEWER, OLDER)]


@needs_real_backup
def test_ids_are_in_the_order_of_the_snapshots():
    with served(REAL) as image:
        assert apfs_snapshot_ids(image) == [f'{MACHINE}/{NEWER}', f'{MACHINE}/{OLDER}']


@needs_real_backup
def test_deleted_file_is_only_in_the_older_snapshot():
    with served(REAL) as image:
        found = {s.date: (synthetic(s) / 'gone.txt').exists() for s in apfs_snapshots(image)}
    assert found == {NEWER: False, OLDER: True}


@needs_real_backup
def test_reads_the_files_of_each_snapshot():
    dates = []
    with served(REAL) as image:
        for snapshot in apfs_snapshots(image):
            dates.append(snapshot.date)
            plain = synthetic(snapshot) / 'plain'
            assert (plain / 'small.txt').read_bytes() == b'hello compressed world\n' * 40
            assert snapshot.read_fork(plain / 'rsrconly') == b'FONTDATA' * 500
            assert snapshot.read_fork(plain / 'small.txt') == b''
            assert snapshot.read_fork(plain) == b''
            with pytest.raises(FileNotFoundError):
                snapshot.read_fork(plain / 'absent')
    assert dates == [NEWER, OLDER]


@needs_real_backup
def test_mount_is_gone_after_the_last_snapshot():
    with served(REAL) as image:
        folders = [s.volumes['Data'] for s in apfs_snapshots(image)]
        mounts = Path('/proc/mounts').read_text()
    assert len(folders) == 2
    assert not any(str(folder.parents[2]) in mounts or folder.exists() for folder in folders)


@pytest.mark.parametrize('read', [lambda image: next(apfs_snapshots(image)), apfs_snapshot_ids])
def test_volume_without_backups_is_rejected(read):
    with served(FIXTURES / GENERATED, 'test-pass') as image, pytest.raises(NotTimeMachine):
        read(image)


def test_image_without_apfs_is_an_error():
    with pytest.raises(RuntimeError):
        apfs_snapshot_ids(FIXTURES / 'lzvn.dmg')


def test_absent_snapshot_is_an_error():
    with served(FIXTURES / GENERATED, 'test-pass') as image:
        with pytest.raises(RuntimeError, match='snap'):
            with mount_apfs(image, 12345):
                pass


@pytest.mark.parametrize('name', ['attribute.txt', 'fork.txt'])
def test_reads_a_compressed_file(name):
    with generated_volume() as root:
        data = (root / 'comp' / name).read_bytes()
    assert digest(data) == EXPECTED[GENERATED][f'comp/{name}']


def test_large_resource_fork_is_read_in_slices():
    with generated_volume() as root:
        path = root / 'plain/bigrsrc'
        slices = [os.getxattr(path, f'com.apple.ResourceFork#{number}') for number in range(5)]
        with pytest.raises(OSError) as absent:
            os.getxattr(path, 'com.apple.absent#0')
    assert [len(data) for data in slices] == [65536, 65536, 65536, 8192, 0]
    assert digest(b''.join(slices)) == EXPECTED[GENERATED][f'plain/bigrsrc{RSRC}']
    assert absent.value.errno == errno.ENODATA


def test_read_fork_joins_the_slices():
    with generated_volume() as root:
        assert digest(read_apfs_fork(root / 'plain/bigrsrc')) == EXPECTED[GENERATED][f'plain/bigrsrc{RSRC}']


@pytest.mark.parametrize('name', ['attribute.txt', 'fork.txt'])
def test_compression_storage_is_not_a_resource_fork(name):
    with generated_volume() as root:
        assert read_apfs_fork(root / 'comp' / name) == b''


def test_attributes_are_never_cut_short():
    with generated_volume() as root:
        # larger than the buffer Python tries first
        assert os.getxattr(root / 'plain/rsrconly', 'com.apple.ResourceFork') == b'FONTDATA' * 500
        with pytest.raises(OSError):
            os.getxattr(root / 'plain/bigrsrc', 'com.apple.ResourceFork')


def test_reads_an_encrypted_volume():
    with served(FIXTURES / ENCRYPTED_VOLUME) as image, mount_apfs(image, password='test-pass') as root:
        assert digest((root / 'plain/big.txt').read_bytes()) == EXPECTED[ENCRYPTED_VOLUME]['plain/big.txt']


@pytest.mark.parametrize('password', ['wrong', '', None])
def test_wrong_password_of_a_volume_raises(password):
    with served(FIXTURES / ENCRYPTED_VOLUME) as image:
        with pytest.raises(WrongPassword):
            with mount_apfs(image, password=password):
                pass


def test_reads_a_sparse_file():
    with generated_volume() as root:
        assert digest((root / 'plain/sparse').read_bytes()) == EXPECTED[GENERATED]['plain/sparse']


# the last line is in a block that is only read in part
@pytest.mark.parametrize('line', [b'\nline 30000 ', b'\nline 59999 '])
def test_unreadable_block_of_a_file_is_an_error(line):
    bundle = DamagedBundle(FIXTURES / GENERATED, 'test-pass')
    bundle.make_unreadable(line)
    with damaged_volume(bundle) as root:
        with raises_io_error():
            (root / 'plain/big.txt').read_bytes()
        assert (root / 'plain/small.txt').read_bytes() == b'hello compressed world\n' * 40


def test_unreadable_block_of_a_resource_fork_is_an_error():
    bundle = DamagedBundle(FIXTURES / GENERATED, 'test-pass')
    # in the second slice
    bundle.make_unreadable(random.Random(2).randbytes(200 * 1024)[100000:100032])
    with damaged_volume(bundle) as root:
        path = root / 'plain/bigrsrc'
        assert len(os.getxattr(path, 'com.apple.ResourceFork#0')) == 65536
        with raises_io_error():
            os.getxattr(path, 'com.apple.ResourceFork#1')
        with raises_io_error():
            read_apfs_fork(path)


def test_unreadable_block_of_an_attribute_is_an_error():
    bundle = DamagedBundle(FIXTURES / GENERATED, 'test-pass')
    bundle.make_unreadable(b'FONTDATA' * 500)
    with damaged_volume(bundle) as root, raises_io_error():
        os.getxattr(root / 'plain/rsrconly', 'com.apple.ResourceFork')


@pytest.mark.parametrize('damage', ['changed', 'cut short'])
def test_damaged_compressed_block_is_an_error(damage):
    bundle = DamagedBundle(FIXTURES / GENERATED, 'test-pass')
    with damaged_volume(bundle) as root:
        start = os.getxattr(root / 'comp/fork.txt', 'com.apple.ResourceFork#0')[:BLOCK]
    # the fork has a header, the size of its only resource, and the number of blocks
    # before the table with the offset and size of each block
    table = 256 + 4 + 4
    for fork in bundle.find(start):
        if damage == 'changed':
            position = fork + 2000
            bundle.replaced[position] = start[2000] ^ 0xff
        else:
            # the second lowest byte of the size of the first block
            position = fork + table + 5
            bundle.replaced[position] = start[table + 5] // 2
    with damaged_volume(bundle) as root:
        with raises_io_error():
            (root / 'comp/fork.txt').read_bytes()


def test_unreadable_volume_is_an_error():
    bundle = DamagedBundle(FIXTURES / GENERATED, 'test-pass')
    with served_bundle(bundle) as image:
        with pytest.raises(NotTimeMachine):
            apfs_snapshot_ids(image)
    # the magic number follows the 32 bytes of the object header
    bundle.unreadable = {offset - 32 for offset in bundle.find(b'APSB') if offset % BLOCK == 32}
    with served_bundle(bundle) as image:
        with pytest.raises(RuntimeError, match='superblock of volume 0'):
            apfs_snapshot_ids(image)
