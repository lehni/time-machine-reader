"""The AppleDouble files that hold what only a Mac file system keeps with a file."""

import os
import struct

MAGIC = 0x00051607
VERSION = 0x00020000
RESOURCE_FORK, FINDER_INFO = 2, 9
# where the Finder info starts, after the header and the descriptors of the two entries
FINDER_INFO_OFFSET = 50
# the attributes start after the Finder info, two padding bytes and their own header
ATTRIBUTES_OFFSET = 120


def pack(finder_info: bytes, resource_fork: bytes, xattrs: dict[str, bytes]) -> bytes:
    """Lay out a `._` file the way macOS does, with the other attributes behind the Finder info."""
    names = [os.fsencode(name) + b'\0' for name in xattrs]
    # each record of the attribute table is padded to 4 bytes
    sizes = [(11 + len(name) + 3) // 4 * 4 for name in names]
    data_start = ATTRIBUTES_OFFSET + sum(sizes)
    table = data = b''
    for name, size, value in zip(names, sizes, xattrs.values()):
        record = struct.pack('>IIHB', data_start + len(data), len(value), 0, len(name)) + name
        table += record.ljust(size, b'\0')
        data += value
    end = data_start + len(data)
    header = struct.pack('>II16sH', MAGIC, VERSION, b'Mac OS X'.ljust(16), 2)
    header += struct.pack('>III', FINDER_INFO, FINDER_INFO_OFFSET, end - FINDER_INFO_OFFSET)
    header += struct.pack('>III', RESOURCE_FORK, end, len(resource_fork))
    header += finder_info.ljust(32, b'\0') + bytes(2)
    header += struct.pack('>4sIIII12xHH', b'ATTR', 0, end, data_start, len(data), 0, len(xattrs))
    return header + table + data + resource_fork
