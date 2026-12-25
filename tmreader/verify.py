"""Check copies against the backup, and the decoder that read it against a second one."""

import errno
import hashlib
import os
import stat
import struct
import zlib
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal, Protocol

import pyfmos
import pyfshfs

from tmreader.copy import pack_metadata, read_metadata, sidecar_path
from tmreader.readers import is_compressed, read_apfs_xattr
from tmreader.walk import Entry

BUFFER = 1 << 20
# compressed files in a resource fork are split into chunks of this size
CHUNK = 65536
# the compression types that keep the data in the attribute, and in the resource fork
ZLIB, LZVN, LZFSE = (3, 4), (7, 8), (11, 12)
COMPRESSED = ZLIB + LZVN + LZFSE
# not compressed after all, but kept in the attribute
STORED = 9


@dataclass
class Result:
    status: Literal['verified', 'failed', 'unverified']
    # of the file content; 0 and empty for folders, symlinks and what failed
    size: int = 0
    sha256: str = ''
    reason: str = ''


class SecondReader(Protocol):
    """Checks what the file system program made of a file, as far as there is another way to read it."""

    def read(self, entry: Entry) -> bytes | None:
        """The content of a compressed file, or None if its compression type is not known."""

    def read_fork(self, entry: Entry) -> bytes | None:
        """The resource fork of a file, or None if there is no second way to read it."""


def verify(entry: Entry, out: Path, second: SecondReader) -> Result:
    """Compare the copy of an entry, and its metadata, with a fresh read of the source.

    That cannot reveal a wrong decoder, so for compressed files the second reader has to agree too.
    """
    try:
        if entry.error:
            raise entry.error
        kind = stat.S_IFMT(entry.source.lstat().st_mode)
        _require(kind in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK), 'it is no file, folder or symlink')
        _require(stat.S_IFMT(out.lstat().st_mode) == kind, 'the copy is of another kind')
        result = Result('verified')
        if stat.S_ISREG(kind):
            result = _verify_content(entry, out, second)
        elif stat.S_ISLNK(kind):
            _require(os.readlink(out) == os.readlink(entry.source), 'the copy has another target')
        _verify_metadata(entry, out, second if stat.S_ISREG(kind) else None)
        return result
    except (OSError, ValueError) as error:
        return Result('failed', reason=str(error))


class HfsSecondReader:
    """Reads an HFS+ volume with libfshfs. Close it before the image goes away."""

    def __init__(self, image: Path):
        self._file = open(image, 'rb')
        self._volume = pyfshfs.volume()
        try:
            self._volume.open_file_object(self._file)
        except BaseException:
            self._file.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._volume.close()
        self._file.close()

    def read(self, entry: Entry) -> bytes | None:
        if _read_compression(entry)[0] in COMPRESSED:
            return _read_all(self._find(entry))

    def read_fork(self, entry: Entry) -> bytes | None:
        fork = self._find(entry).get_resource_fork()
        return _read_all(fork) if fork else b''

    def _find(self, entry):
        identifier = entry.source.stat().st_ino
        found = self._volume.get_file_entry_by_identifier(identifier)
        if not found:
            raise OSError(errno.ENOENT, f'the second reader finds no file {identifier}', str(entry.source))
        return found


class ApfsSecondReader:
    """Decodes compressed files again from their stored data, which still comes from apfs-fuse.

    The LZVN and LZFSE decoders are other ones, from libfmos. For zlib both use the same library, so
    this only checks how apfs-fuse finds and joins the chunks.
    """

    def read(self, entry: Entry) -> bytes | None:
        kind, size, data = _read_compression(entry)
        if kind == STORED or kind in COMPRESSED:
            return _decode(kind, size, data, lambda: read_apfs_xattr(entry.source, 'com.apple.ResourceFork'))

    def read_fork(self, entry: Entry) -> bytes | None:
        return None


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _verify_content(entry, out, second):
    compressed = is_compressed(entry.source, entry.snapshot.xattr_prefix)
    # hfsfuse returns too little, without an error, if it cannot read or decode a chunk; for a
    # moment stat() then tells that length too, so the copying before would hide it
    expected_size = _read_compression(entry)[1] if compressed else entry.source.stat().st_size
    size, digest = _hash(entry.source)
    _require(size == expected_size, 'the source does not have its full length')
    _require(_hash(out) == (size, digest), 'the copy has different content')
    if compressed:
        content = second.read(entry)
        if content is None:
            return Result('unverified', size, digest, 'no second reader for this type of compression')
        same = len(content) == size and hashlib.sha256(content).hexdigest() == digest
        _require(same, 'the second reader got different content')
    return Result('verified', size, digest)


def _verify_metadata(entry, out, second):
    finder_info, resource_fork, xattrs = read_metadata(entry)
    fork = second.read_fork(entry) if second else None
    _require(fork is None or fork == resource_fork, 'the second reader got a different resource fork')
    metadata = pack_metadata(finder_info, resource_fork, xattrs)
    # without metadata, what is at that path is a file of its own
    if metadata is not None:
        _require(sidecar_path(out).read_bytes() == metadata, 'the sidecar has different content')


def _hash(path):
    size = 0
    digest = hashlib.sha256()
    with open(path, 'rb') as file:
        while data := file.read(BUFFER):
            size += len(data)
            digest.update(data)
    return size, digest.hexdigest()


def _read_all(stream):
    return b''.join(iter(lambda: stream.read_buffer(BUFFER), b''))


def _read_compression(entry):
    """The compression type of a file, the size of its content, and the data in the attribute."""
    name = f'{entry.snapshot.xattr_prefix}com.apple.decmpfs'
    attribute = os.getxattr(entry.source, name, follow_symlinks=False)
    _require(len(attribute) >= 16 and attribute[:4] == b'fpmc', 'the compression attribute is damaged')
    return *struct.unpack_from('<IQ', attribute, 4), attribute[16:]


def _decode(kind, size, data, read_fork):
    try:
        if not size:
            return b''
        # the odd types
        if kind % 2:
            return _decode_chunk(kind, data, size)
        fork = read_fork()
        ranges = _chunk_ranges(kind, fork)
        _require(len(ranges) == (size + CHUNK - 1) // CHUNK, 'the number of compressed chunks does not fit the size')
        return b''.join(
            _decode_chunk(kind, fork[start:end], min(CHUNK, size - index * CHUNK))
            for index, (start, end) in enumerate(ranges)
        )
    except (struct.error, zlib.error) as error:
        raise ValueError(f'the second reader cannot decode the file: {error}') from error


def _chunk_ranges(kind, fork):
    """Where the chunks start and end in the resource fork."""
    if kind in ZLIB:
        # a real resource fork: its header tells where the only resource is, which starts with its size
        base = struct.unpack_from('>I', fork)[0] + 4
        count = struct.unpack_from('<I', fork, base)[0]
        table = struct.unpack_from(f'<{2 * count}I', fork, base + 4)
        return [(base + offset, base + offset + length) for offset, length in zip(table[::2], table[1::2])]
    # only the offsets, up to the end of the last chunk
    count = struct.unpack_from('<I', fork)[0] // 4
    return list(pairwise(struct.unpack_from(f'<{count}I', fork)))


def _decode_chunk(kind, data, size):
    if kind == STORED:
        _require(data[:1] == b'\xcc', 'the second reader does not know this kind of stored data')
        return data[1:]
    # a marker comes before what did not get smaller
    if kind in ZLIB:
        # only the lower half counts, which is 8 in zlib data
        return data[1:] if data and data[0] & 0x0f == 0x0f else zlib.decompress(data)
    if kind in LZVN:
        return data[1:] if data[:1] == b'\x06' else pyfmos.lzvn_decompress(data, size)
    return data[1:] if data[:1] == b'\xff' else pyfmos.lzfse_decompress(data, size)
