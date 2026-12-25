import errno
import json
import os
import random
import struct
import zlib
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from damaged_bundle import DamagedBundle, raises_io_error, served_bundle
from tmreader.copy import copy_entry, pack_metadata, read_metadata, reserve
from tmreader.readers import Snapshot, mount_apfs, mount_hfs, read_apfs_fork, read_apfs_xattr, read_hfs_fork
from tmreader.unlock import Bundle
from tmreader.verify import ApfsSecondReader, HfsSecondReader, verify
from tmreader.walk import Entry

FIXTURES = Path(__file__).parent / 'fixtures'
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())
HFS, APFS = 'hfs-aes256.sparsebundle', 'apfs-aes256.sparsebundle'
RSRC = '/..namedfork/rsrc'
DIR = 'Backups.backupdb/Host/2026-02-01-000000/HD/dir'
TEXT = b'hello compressed world\n' * 1000
# TEXT as encoded by Apple's libcompression
LZFSE_TEXT = bytes.fromhex(
    '62767832d85900001c00d000000b0000a315d51b7e1a0000950000003becd00ecf01c0040000264c0000000078115e977b00807b'
    '000000000000000000000000000000e0630000000000e06300000000000000000000000000000000806fe0ad782be01b001e8f6f'
    '80d7e31be0adf818806f0000000000000000000000000000000000000000000000000000000000000000000000003861dc39cd31'
    '996a8421720000000000000000000056d6ffffffffffff7fffffffffc7ff2f0062767824'
)


def hfs_entry(root, name):
    return Entry('latest', 'HD', name, root / name, Snapshot('hfs', 'Host', '1', {}, False, 'user.', read_hfs_fork))


def apfs_entry(root, name):
    return Entry('latest', 'HD', name, root / name, Snapshot('apfs', 'Host', '1', {}, False, '', read_apfs_fork))


def copy(entry, dest):
    return copy_entry(entry, reserve(entry, dest, set()))


@contextmanager
def hfs_volume(bundle=None):
    with served_bundle(bundle or Bundle(FIXTURES / HFS, 'test-pass')) as image, mount_hfs(image) as root:
        with HfsSecondReader(image) as second:
            yield root, second


@contextmanager
def apfs_volume(bundle=None):
    with served_bundle(bundle or Bundle(FIXTURES / APFS, 'test-pass')) as image, mount_apfs(image) as root:
        yield root, ApfsSecondReader()


def change_byte(path, position):
    data = bytearray(path.read_bytes())
    data[position] ^= 1
    path.write_bytes(data)


def compressed_file(path, kind, stored, content):
    """A file with the attribute of a compressed one, whose content stands for what the first decoder returns."""
    path.write_bytes(content)
    os.setxattr(path, 'user.com.apple.decmpfs', struct.pack('<4sIQ', b'fpmc', kind, len(content)) + stored)
    return hfs_entry(path.parent, path.name)


@pytest.mark.parametrize('volume, entry, name', [(hfs_volume, hfs_entry, HFS), (apfs_volume, apfs_entry, APFS)])
def test_everything_in_the_fixtures_is_verified(tmp_path, volume, entry, name):
    files = [path for path in EXPECTED[name] if not path.endswith(RSRC)]
    with volume() as (root, second):
        for path in files:
            item = entry(root, path)
            result = verify(item, copy(item, tmp_path), second)
            assert (result.status, result.reason) == ('verified', ''), path
            assert result.sha256 == EXPECTED[name][path]
            assert result.size == item.source.stat().st_size
    assert files


# zlib, LZVN and LZFSE, in the attribute, there without getting smaller, and in the resource fork with one such block
@pytest.mark.parametrize('name', [
    'type3', 'type3-raw', 'type4', 'type7', 'type7-raw', 'type8', 'type11', 'type11-raw', 'type12',
])
@pytest.mark.parametrize('fs', ['hfs', 'apfs'])
def test_each_type_of_compression_is_verified(tmp_path, fs, name):
    image = FIXTURES / f'compressed-{fs}.dmg'
    if fs == 'hfs':
        mounted, second, make_entry = mount_hfs(image), HfsSecondReader(image), hfs_entry
    else:
        mounted, second, make_entry = mount_apfs(image), nullcontext(ApfsSecondReader()), apfs_entry
    with mounted as root, second as reader:
        entry = make_entry(root, name)
        result = verify(entry, copy(entry, tmp_path), reader)
    assert (result.status, result.reason) == ('verified', '')
    assert result.sha256 == EXPECTED[image.name][name]


def test_changed_byte_of_the_copy_is_failed(tmp_path):
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, 'plain/big.txt')
        out = copy(entry, tmp_path)
        change_byte(out, 500000)
        assert verify(entry, out, second).status == 'failed'


def test_copy_that_is_absent_or_cut_short_is_failed(tmp_path):
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, 'plain/big.txt')
        out = copy(entry, tmp_path)
        os.truncate(out, 1000)
        assert verify(entry, out, second).status == 'failed'
        out.unlink()
        assert verify(entry, out, second).status == 'failed'


def test_wrong_output_of_the_first_decoder_is_failed(tmp_path):
    with mount_hfs(FIXTURES / 'lzvn.dmg') as root, HfsSecondReader(FIXTURES / 'lzvn.dmg') as second:
        entry = hfs_entry(root, 'repro.txt')
        assert verify(entry, copy(entry, tmp_path / 'good'), second).status == 'verified'

        # what the unpatched decoder did: wrong bytes at the end of a chunk, and the same ones in the copy
        source = tmp_path / 'repro.txt'
        source.write_bytes(entry.source.read_bytes())
        change_byte(source, 65535)
        os.setxattr(source, 'user.com.apple.decmpfs', os.getxattr(entry.source, 'user.com.apple.decmpfs'))
        wrong = hfs_entry(tmp_path, 'repro.txt')

        class ReaderOfTheOriginal:
            """Finds the original in the image, which the changed file is not part of."""

            def read(self, _):
                return second.read(entry)

            def read_fork(self, _):
                return second.read_fork(entry)

        result = verify(wrong, copy(wrong, tmp_path / 'bad'), ReaderOfTheOriginal())
        assert (result.status, result.reason) == ('failed', 'the second reader got different content')


@pytest.mark.parametrize('kind, stored, content, status', [
    (3, zlib.compress(TEXT), TEXT, 'verified'),
    (3, b'\xffshort', b'short', 'verified'),
    (7, b'\x06short', b'short', 'verified'),
    (9, b'\xccshort', b'short', 'verified'),
    (11, b'\xffshort', b'short', 'verified'),
    (11, LZFSE_TEXT, TEXT, 'verified'),
    (3, b'', b'', 'verified'),
    # valid, but of other content, or of another length than the header says
    (3, zlib.compress(TEXT[::-1]), TEXT, 'failed'),
    (3, zlib.compress(TEXT[:-1]), TEXT, 'failed'),
    (3, zlib.compress(TEXT)[:-9], TEXT, 'failed'),
    (9, b'-short', b'short', 'failed'),
    (11, LZFSE_TEXT[:100], TEXT, 'failed'),
    (99, b'', TEXT, 'unverified'),
], ids=[
    'zlib', 'raw zlib', 'raw lzvn', 'stored', 'raw lzfse', 'lzfse', 'empty',
    'other content', 'other length', 'cut zlib', 'unknown marker', 'cut lzfse', 'unknown type',
])
def test_second_reader_of_apfs_decodes_the_attribute(tmp_path, kind, stored, content, status):
    entry = compressed_file(tmp_path / 'file', kind, stored, content)
    assert verify(entry, copy(entry, tmp_path / 'dest'), ApfsSecondReader()).status == status


def test_unknown_compression_type_is_unverified_on_hfs(tmp_path):
    entry = compressed_file(tmp_path / 'file', 99, b'', TEXT)
    with HfsSecondReader(FIXTURES / 'lzvn.dmg') as second:
        assert second.read(entry) is None


# hfsfuse ignores that a compressed chunk cannot be read, and returns too little
@pytest.mark.parametrize('position', [100000, -5000])
def test_unreadable_block_of_a_compressed_hfs_file_is_failed(tmp_path, position):
    with hfs_volume() as (root, second):
        stored = Path(f'{root}/comp/ditto/big.txt..rsrc').read_bytes()
        intact = copy(hfs_entry(root, 'comp/ditto/big.txt'), tmp_path / 'intact')
    bundle = DamagedBundle(FIXTURES / HFS, 'test-pass')
    bundle.make_unreadable(stored[position:][:32])
    with hfs_volume(bundle) as (root, second):
        entry = hfs_entry(root, 'comp/ditto/big.txt')
        out = copy(entry, tmp_path / 'damaged')
        assert out.read_bytes() != intact.read_bytes()
        result = verify(entry, out, second)
        assert (result.status, result.reason) == ('failed', 'the source does not have its full length')
        # it would be noticed without the length too
        with pytest.raises(OSError):
            second.read(entry)


def test_compressed_hfs_file_whose_attribute_is_not_found_is_failed(tmp_path):
    with hfs_volume() as (root, _):
        identifier = (root / 'comp/ditto/big.txt').stat().st_ino
    name = 'com.apple.decmpfs'
    key = struct.pack('>IIH', identifier, 0, len(name)) + name.encode('utf-16-be')
    bundle = DamagedBundle(FIXTURES / HFS, 'test-pass')
    for offset in bundle.find(key):
        bundle.replaced[offset + len(key) - 1] = ord('t')
    with hfs_volume(bundle) as (root, second):
        entry = hfs_entry(root, 'comp/ditto/big.txt')
        # only the flag in the catalog still tells that it is not just an empty file with a fork
        out = tmp_path / 'big.txt'
        out.touch()
        out.with_name('._big.txt').write_bytes(pack_metadata(*read_metadata(entry)))
        assert verify(entry, out, second).status == 'failed'
        with raises_io_error():
            copy(entry, tmp_path / 'dest')


def test_too_low_block_count_of_a_compressed_apfs_file_is_failed(tmp_path):
    bundle = DamagedBundle(FIXTURES / APFS, 'test-pass')
    with apfs_volume(bundle) as (root, _):
        start = read_apfs_xattr(root / 'comp/fork.txt', 'com.apple.ResourceFork')[:4096]
    # after the header of the fork and the size of its only resource
    count = 256 + 4
    for fork in bundle.find(start):
        bundle.replaced[fork + count] = start[count] - 1
    with apfs_volume(bundle) as (root, second):
        entry = apfs_entry(root, 'comp/fork.txt')
        out = copy(entry, tmp_path)
        assert out.read_bytes().endswith(bytes(1000))
        assert verify(entry, out, second).status == 'failed'


def test_changed_resource_fork_in_the_sidecar_is_failed(tmp_path):
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, f'{DIR}/bigrsrc')
        out = copy(entry, tmp_path)
        change_byte(out.with_name('._bigrsrc'), -1000)
        assert verify(entry, out, second).status == 'failed'
        out.with_name('._bigrsrc').unlink()
        assert verify(entry, out, second).status == 'failed'


def test_fork_that_the_second_reader_disagrees_with_is_failed(tmp_path):
    fork = random.Random(2).randbytes(200 * 1024)
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, f'{DIR}/bigrsrc')
        assert second.read_fork(entry) == fork
        entry.snapshot.read_fork = lambda path: fork[:-1] + b'-'
        result = verify(entry, copy(entry, tmp_path), second)
        assert (result.status, result.reason) == ('failed', 'the second reader got a different resource fork')


def test_folder_is_verified_unless_something_else_is_there(tmp_path):
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, 'plain')
        out = copy(entry, tmp_path)
        assert verify(entry, out, second).status == 'verified'
        out.rmdir()
        assert verify(entry, out, second).status == 'failed'
        out.symlink_to(tmp_path)
        assert verify(entry, out, second).status == 'failed'


def test_symlink_is_verified_if_it_has_the_same_target(tmp_path):
    with hfs_volume() as (root, second):
        entry = hfs_entry(root, 'Backups.backupdb/Host/Latest')
        out = copy(entry, tmp_path)
        assert verify(entry, out, second).status == 'verified'
        out.unlink()
        out.symlink_to('elsewhere')
        assert verify(entry, out, second).status == 'failed'


def test_other_kinds_are_failed(tmp_path):
    os.mkfifo(tmp_path / 'source')
    os.mkfifo(tmp_path / 'out')
    result = verify(hfs_entry(tmp_path, 'source'), tmp_path / 'out', ApfsSecondReader())
    assert result.status == 'failed'


def test_entry_that_could_not_be_read_is_failed(tmp_path):
    entry = hfs_entry(tmp_path, 'file')
    entry.error = OSError(errno.EIO, 'unreadable')
    result = verify(entry, tmp_path / 'out', ApfsSecondReader())
    assert (result.status, result.size, result.sha256) == ('failed', 0, '')
    assert 'unreadable' in result.reason
