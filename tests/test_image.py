import os
from pathlib import Path

import pytest

from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.unlock import Bundle

FIXTURES = Path(__file__).parent / 'fixtures'


def open_fixture(name):
    bundle = Bundle(FIXTURES / f'{name}.sparsebundle', 'test-pass')
    return bundle, find_partition(bundle.read)


def read_at(path, offset, length):
    with open(path, 'rb') as file:
        file.seek(offset)
        return file.read(length)


@pytest.mark.parametrize('name', ['hfs-aes128', 'hfs-aes256'])
def test_serves_the_hfs_volume(name):
    with serve(*open_fixture(name)) as path:
        assert read_at(path, 1024, 2) in (b'H+', b'HX')


def test_serves_the_apfs_container():
    with serve(*open_fixture('apfs-aes256')) as path:
        assert read_at(path, 32, 4) == b'NXSB'


def test_served_file_holds_only_the_partition():
    bundle, partition = open_fixture('hfs-aes256')
    with serve(bundle, partition) as path:
        assert path.stat().st_size == partition.size
        end = partition.offset + partition.size
        assert read_at(path, partition.size - 4096, 8192) == bundle.read(end - 4096, 4096)


def test_served_file_cannot_be_written():
    with serve(*open_fixture('hfs-aes128')) as path:
        with pytest.raises(OSError):
            open(path, 'r+b')


@pytest.mark.parametrize('error', [None, KeyError])
def test_mount_is_gone_after_the_block(error):
    try:
        with serve(*open_fixture('hfs-aes128')) as path:
            assert os.path.ismount(path.parent)
            if error:
                raise error
    except KeyError:
        pass
    assert not path.parent.exists()
    assert str(path.parent) not in Path('/proc/mounts').read_text()


def test_mount_is_removed_while_the_file_is_still_open():
    with serve(*open_fixture('hfs-aes128')) as path:
        file = open(path, 'rb')
    assert str(path.parent) not in Path('/proc/mounts').read_text()
    # nothing serves the file any more, which closing it reports
    with pytest.raises(OSError):
        file.close()
