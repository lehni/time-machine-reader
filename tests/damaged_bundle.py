"""Serve images with unreadable or changed blocks."""

import errno
from contextlib import contextmanager

import pytest

from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.unlock import Bundle

BLOCK = 4096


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
def served_bundle(bundle):
    with serve(bundle, find_partition(bundle.read)) as image:
        yield image


def raises_io_error():
    return pytest.raises(OSError, match=rf'\[Errno {errno.EIO}\]')
