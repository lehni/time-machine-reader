"""Read AppleDouble files back, the way macOS lays them out."""

import struct


def unpack(data):
    """Return `(finder_info, resource_fork, xattrs)`."""
    magic, version, count = struct.unpack_from('>II16xH', data)
    assert (magic, version) == (0x00051607, 0x00020000)
    entries = {}
    for index in range(count):
        kind, offset, length = struct.unpack_from('>III', data, 26 + 12 * index)
        assert offset + length <= len(data)
        entries[kind] = offset, length
    start, length = entries[9]
    finder_info = data[start:start + 32]
    magic, total, data_start, data_length, number = struct.unpack_from('>4s4xIII12x2xH', data, start + 34)
    assert magic == b'ATTR'
    assert total == start + length == data_start + data_length
    xattrs = {}
    position = start + 70
    for _ in range(number):
        offset, size, name_length = struct.unpack_from('>II2xB', data, position)
        assert data_start <= offset and offset + size <= total
        name = data[position + 11:position + 11 + name_length]
        assert name.endswith(b'\0')
        xattrs[name[:-1].decode()] = data[offset:offset + size]
        position += (11 + name_length + 3) // 4 * 4
    assert position <= data_start
    start, length = entries[2]
    return finder_info, data[start:start + length], xattrs
