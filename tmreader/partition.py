"""Find the partition holding the backups in a disk image's GUID partition table."""

import struct
from dataclasses import dataclass
from typing import Literal

# partition type GUIDs, in the byte order they have on disk
HFS_TYPE = bytes.fromhex('005346480000aa11aa1100306543ecac')
APFS_TYPE = bytes.fromhex('ef57347c0000aa11aa1100306543ecac')
KINDS = {HFS_TYPE: 'hfs', APFS_TYPE: 'apfs'}
SECTOR_SIZES = (512, 4096)


class NoPartition(Exception):
    pass


@dataclass
class Partition:
    kind: Literal['hfs', 'apfs']
    offset: int
    size: int


def find_partition(read) -> Partition:
    """Return the first HFS+ or APFS partition, with `read(offset, length)` reading the image."""
    # the images Time Machine creates hold an APFS container without a partition table
    superblock = read(0, 48)
    if superblock[32:36] == b'NXSB':
        block_size, block_count = struct.unpack_from('<IQ', superblock, 36)
        return Partition('apfs', 0, block_size * block_count)
    for sector in SECTOR_SIZES:
        # the header is in the second sector
        header = read(sector, 92)
        if header[:8] != b'EFI PART':
            continue
        table, count, entry_size = struct.unpack_from('<QII', header, 72)
        entries = read(table * sector, count * entry_size)
        for start in range(0, len(entries), entry_size):
            kind = KINDS.get(entries[start:start + 16])
            if kind:
                first, last = struct.unpack_from('<QQ', entries, start + 32)
                return Partition(kind, first * sector, (last - first + 1) * sector)
    raise NoPartition('no HFS+ or APFS partition found')
