import struct
from pathlib import Path

import pytest

from tmreader.partition import APFS_TYPE, HFS_TYPE, NoPartition, Partition, find_partition
from tmreader.unlock import Bundle

FIXTURES = Path(__file__).parent / 'fixtures'
EFI_TYPE = bytes.fromhex('28732ac11ff8d211ba4b00a0c93ec93b')


def make_disk(sector, types):
    """A disk with a GPT whose partition n covers the sectors 10 * n to 10 * n + 4."""
    disk = bytearray(3 * sector)
    struct.pack_into('<8s', disk, sector, b'EFI PART')
    struct.pack_into('<QII', disk, sector + 72, 2, len(types), 128)
    for number, kind in enumerate(types, 1):
        entry = 2 * sector + 128 * (number - 1)
        struct.pack_into('<16s16xQQ', disk, entry, kind, 10 * number, 10 * number + 4)
    return lambda offset, length: bytes(disk[offset:offset + length])


@pytest.mark.parametrize('name, kind', [('hfs-aes128', 'hfs'), ('hfs-aes256', 'hfs'), ('apfs-aes256', 'apfs')])
def test_finds_the_partition_of_a_fixture(name, kind):
    bundle = Bundle(FIXTURES / f'{name}.sparsebundle', 'test-pass')
    partition = find_partition(bundle.read)
    assert partition.kind == kind
    assert 0 < partition.offset < partition.offset + partition.size <= bundle.size


@pytest.mark.parametrize('sector', [512, 4096])
@pytest.mark.parametrize('type_guid, kind', [(HFS_TYPE, 'hfs'), (APFS_TYPE, 'apfs')])
def test_skips_other_partitions(sector, type_guid, kind):
    read = make_disk(sector, [EFI_TYPE, type_guid])
    assert find_partition(read) == Partition(kind, 20 * sector, 5 * sector)


def test_finds_a_container_without_partition_table():
    # how Time Machine itself creates its images
    disk = bytes(32) + struct.pack('<4sIQ', b'NXSB', 4096, 1000) + bytes(8192)
    assert find_partition(lambda offset, length: disk[offset:offset + length]) == Partition('apfs', 0, 4096 * 1000)


@pytest.mark.parametrize('read', [make_disk(512, [EFI_TYPE]), lambda offset, length: bytes(length)])
def test_raises_without_a_backup_partition(read):
    with pytest.raises(NoPartition):
        find_partition(read)


@pytest.mark.parametrize('offset, layout, value', [
    # the size of an entry, and the number of them
    (512 + 84, '<I', 0),
    (512 + 84, '<I', 127),
    (512 + 84, '<I', 1 << 31),
    (512 + 80, '<I', 1025),
    # more entries than the disk holds
    (512 + 80, '<I', 1000),
    # the last sector, before the first one
    (1024 + 40, '<Q', 9),
])
def test_damaged_partition_table_raises(offset, layout, value):
    disk = bytearray(make_disk(512, [HFS_TYPE])(0, 1536))
    struct.pack_into(layout, disk, offset, value)
    with pytest.raises(NoPartition):
        find_partition(lambda offset, length: bytes(disk[offset:offset + length]))


@pytest.mark.parametrize('disk', [bytes(32) + b'NXSB', bytes(512) + b'EFI PART'], ids=['apfs', 'gpt'])
def test_short_disk_raises(disk):
    with pytest.raises(NoPartition):
        find_partition(lambda offset, length: disk[offset:offset + length])
