from appledouble_reader import unpack
from tmreader.appledouble import pack


def test_packs_finder_info_resource_fork_and_attributes():
    xattrs = {'com.apple.quarantine': b'0081;x', 'a': b'', 'odd name': bytes(70000)}
    finder_info = bytes(range(32))
    assert unpack(pack(finder_info, b'fork' * 100, xattrs)) == (finder_info, b'fork' * 100, xattrs)


def test_missing_finder_info_is_zeros():
    assert unpack(pack(b'', b'fork', {})) == (bytes(32), b'fork', {})
