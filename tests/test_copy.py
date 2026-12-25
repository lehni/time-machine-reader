import errno
import os
import stat
import subprocess
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import pytest

from appledouble_reader import unpack
from tmreader.copy import copy_entry
from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.readers import Snapshot, hfs_snapshots, mount_apfs, read_apfs_fork, read_apfs_xattr
from tmreader.unlock import Bundle
from tmreader.walk import Entry

FIXTURES = Path(__file__).parent / 'fixtures'
FINDER_INFO = b'TEXTttxt' + bytes(24)


def snapshot(fs='hfs', prefix='user.', fork=b''):
    return Snapshot(fs, 'Host', '1', {}, True, prefix, lambda path: fork)


def entry(source, relpath=None, of=None):
    return Entry('latest', 'HD', relpath or source.name, source, of or snapshot())


def make(path, content=b'data'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def folder(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


def files_below(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_symlink() or not path.is_dir())


@pytest.fixture
def source(tmp_path):
    return folder(tmp_path / 'source')


@pytest.fixture
def dest(tmp_path):
    return tmp_path / 'dest'


@contextmanager
def small_disk(path):
    path.mkdir()
    subprocess.run(['mount', '-t', 'tmpfs', '-o', 'size=64k', 'tmpfs', path], check=True)
    try:
        yield path
    finally:
        subprocess.run(['umount', path], check=True)


def test_copies_content_mode_and_time_without_a_sidecar(source, dest):
    file = make(source / 'file')
    file.chmod(0o440)
    os.utime(file, ns=(1, 1_000_000_123))
    out = copy_entry(entry(file, 'a/file'), dest, set())
    assert out == dest / 'Host/latest/HD/a/file'
    assert out.read_bytes() == b'data'
    assert (stat.S_IMODE(out.stat().st_mode), out.stat().st_mtime_ns) == (0o440, 1_000_000_123)
    assert files_below(dest) == ['Host/latest/HD/a/file']


def test_folder_keeps_its_time_and_stays_writable_while_filled(source, dest):
    inner = folder(source / 'dir')
    file = make(inner / 'file')
    sub = folder(inner / 'sub')
    inner.chmod(0o550)
    os.utime(inner, ns=(1, 5_000))
    taken = set()
    out = copy_entry(entry(inner), dest, taken)
    copy_entry(entry(file, 'dir/file'), dest, taken)
    copy_entry(entry(sub, 'dir/sub'), dest, taken)
    assert out.stat().st_mtime_ns == 5_000
    assert stat.S_IMODE(out.stat().st_mode) == 0o750


def test_symlink_stays_a_symlink(source, dest):
    link = source / 'link'
    link.symlink_to('/nowhere/else')
    os.utime(link, ns=(1, 7_000), follow_symlinks=False)
    out = copy_entry(entry(link), dest, set())
    assert os.readlink(out) == '/nowhere/else'
    assert out.lstat().st_mtime_ns == 7_000


def test_resource_fork_of_a_file_with_an_empty_data_fork_round_trips(dest):
    bundle = Bundle(FIXTURES / 'hfs-aes256.sparsebundle', 'test-pass')
    with serve(bundle, find_partition(bundle.read)) as image:
        for of in hfs_snapshots(image):
            file = of.volumes['HD'].parents[3] / 'plain/rsrconly'
            out = copy_entry(entry(file, of=of), dest, set())
            break
    assert out.read_bytes() == b''
    finder_info, fork, xattrs = unpack(out.with_name('._rsrconly').read_bytes())
    assert (finder_info, fork) == (bytes(32), b'FONTDATA' * 500)
    # neither the fork as an attribute nor what hfsfuse adds of its own
    assert set(xattrs) <= {'com.apple.provenance'}


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_attributes_and_finder_info_go_into_the_sidecar(source, dest, kind):
    path = make(source / 'item') if kind == 'file' else folder(source / 'item')
    os.setxattr(path, 'user.com.apple.FinderInfo', FINDER_INFO)
    os.setxattr(path, 'user.com.apple.quarantine', b'q')
    for name in ('com.apple.decmpfs', 'com.apple.ResourceFork', 'com.apple.fs.symlink',
                 'com.apple.system.Security', 'hfsfuse.record.date_created'):
        os.setxattr(path, f'user.{name}', b'internal')
    out = copy_entry(entry(path), dest, set())
    assert unpack(out.with_name('._item').read_bytes()) == (FINDER_INFO, b'', {'com.apple.quarantine': b'q'})


def test_attributes_of_the_file_system_alone_make_no_sidecar(source, dest):
    file = make(source / 'file')
    os.setxattr(file, 'user.hfsfuse.record.date_created', b'2026')
    copy_entry(entry(file), dest, set())
    assert files_below(dest) == ['Host/latest/HD/file']


def test_reads_a_long_apfs_attribute_in_slices():
    bundle = Bundle(FIXTURES / 'apfs-aes256.sparsebundle', 'test-pass')
    with serve(bundle, find_partition(bundle.read)) as image, mount_apfs(image) as root:
        value = read_apfs_xattr(root / 'plain/bigrsrc', 'com.apple.ResourceFork')
        assert value == read_apfs_fork(root / 'plain/bigrsrc')
        assert len(value) == 200 * 1024


def too_long(monkeypatch, slices):
    """Stands in for attributes over 64 KiB, which no file system here can hold besides resource forks."""
    real = os.getxattr

    def getxattr(path, name, **options):
        if name == 'user.long':
            raise OSError(errno.E2BIG, 'Argument list too long')
        return slices[name] if name in slices else real(path, name, **options)

    monkeypatch.setattr(os, 'getxattr', getxattr)


def test_long_apfs_attribute_is_preserved(source, dest, monkeypatch):
    file = make(source / 'file')
    os.setxattr(file, 'user.long', b'-')
    too_long(monkeypatch, {'user.long#0': b'a' * 65536, 'user.long#1': b'b'})
    out = copy_entry(entry(file, of=snapshot('apfs', prefix='')), dest, set())
    assert unpack(out.with_name('._file').read_bytes())[2] == {'user.long': b'a' * 65536 + b'b'}


def test_attribute_that_cannot_be_read_fails_the_copy(source, dest, monkeypatch):
    file = make(source / 'file')
    os.setxattr(file, 'user.long', b'-')
    too_long(monkeypatch, {})
    with pytest.raises(OSError, match=rf'\[Errno {errno.E2BIG}\]'):
        copy_entry(entry(file), dest, set())
    assert not dest.exists()


@pytest.mark.parametrize('name', ['a' * 256, 'ä' * 200, 'b' * 254])
def test_long_name_is_shortened_and_leaves_room_for_the_sidecar(source, dest, name):
    file = make(source / 'file')
    os.setxattr(file, 'user.note', b'n')
    out = copy_entry(entry(file, name), dest, set())
    assert len(os.fsencode(out.name)) <= 253
    assert out.name[0] == name[0] and out.name[-9] == '~'
    assert out.read_bytes() == b'data'
    assert out.with_name('._' + out.name).exists()


def test_long_folder_name_is_the_same_for_all_that_it_holds(source, dest):
    name = 'd' * 300
    taken = set()
    outer = copy_entry(entry(folder(source / 'dir'), name), dest, taken)
    inner = copy_entry(entry(make(source / 'file'), f'{name}/file'), dest, taken)
    assert inner.parent == outer


@pytest.mark.parametrize('first, second', [
    ('Name', 'name'),
    (unicodedata.normalize('NFC', 'ä'), unicodedata.normalize('NFD', 'ä')),
])
def test_names_that_differ_in_case_or_normalization_both_survive(source, dest, first, second):
    taken = set()
    outs = [copy_entry(entry(make(source / str(i), name.encode()), name), dest, taken)
            for i, name in enumerate([first, second])]
    assert [out.read_bytes() for out in outs] == [first.encode(), second.encode()]
    assert outs[0].name == first
    assert outs[1].name.startswith(f'{second}~')


def test_folders_that_differ_in_case_keep_their_own_content(source, dest):
    file = make(source / 'file')
    taken = set()
    upper = copy_entry(entry(folder(source / 'A'), 'Dir'), dest, taken)
    lower = copy_entry(entry(folder(source / 'B'), 'dir'), dest, taken)
    assert upper != lower
    assert copy_entry(entry(file, 'Dir/file'), dest, taken).parent == upper
    assert copy_entry(entry(file, 'dir/file'), dest, taken).parent == lower


@pytest.mark.parametrize('other', ['file', 'symlink'])
def test_folder_and_another_kind_at_the_same_path_both_survive(source, tmp_path, dest, other):
    elsewhere = folder(tmp_path / 'elsewhere')
    first = source / 'first'
    if other == 'file':
        make(first)
    else:
        first.symlink_to(elsewhere)
    taken = set()
    kept = copy_entry(entry(first, 'x'), dest, taken)
    renamed = copy_entry(entry(folder(source / 'dir'), 'x'), dest, taken)
    child = copy_entry(entry(make(source / 'child'), 'x/child'), dest, taken)
    assert child.parent == renamed != kept
    assert kept.is_symlink() if other == 'symlink' else kept.read_bytes() == b'data'
    assert not list(elsewhere.iterdir())


def test_each_further_file_at_a_taken_path_gets_its_own_name(source, dest):
    taken = set()
    outs = [copy_entry(entry(folder(source / 'dir'), 'x'), dest, taken)]
    for i in range(2):
        outs.append(copy_entry(entry(make(source / str(i), str(i).encode()), 'x'), dest, taken))
    assert len(set(outs)) == 3
    assert [out.read_bytes() for out in outs[1:]] == [b'0', b'1']


def test_sidecar_does_not_overwrite_a_file_of_that_name(source, dest):
    real = make(source / 'real', b'a file of its own')
    described = make(source / 'described')
    os.setxattr(described, 'user.note', b'n')
    taken = set()
    kept = copy_entry(entry(real, '._file'), dest, taken)
    out = copy_entry(entry(described, 'file'), dest, taken)
    assert kept.read_bytes() == b'a file of its own'
    assert unpack(out.with_name('._' + out.name).read_bytes())[2] == {'note': b'n'}


def test_file_of_the_name_of_a_sidecar_does_not_overwrite_it(source, dest):
    described = make(source / 'described')
    os.setxattr(described, 'user.note', b'n')
    taken = set()
    out = copy_entry(entry(described, 'file'), dest, taken)
    real = copy_entry(entry(make(source / 'real'), '._file'), dest, taken)
    assert real != out.with_name('._file')
    assert unpack(out.with_name('._file').read_bytes())[2] == {'note': b'n'}


def test_copying_again_replaces_the_earlier_copy(source, dest):
    file = make(source / 'file')
    file.chmod(0o400)
    first = copy_entry(entry(file), dest, set())
    assert copy_entry(entry(file), dest, set()) == first
    assert files_below(dest) == ['Host/latest/HD/file']


@pytest.mark.parametrize('content, fork', [(bytes(1 << 20), b''), (b'data', bytes(1 << 20))], ids=['data', 'fork'])
def test_full_disk_leaves_no_partial_file(source, tmp_path, content, fork):
    file = make(source / 'file', content)
    with small_disk(tmp_path / 'disk') as disk:
        with pytest.raises(OSError, match=rf'\[Errno {errno.ENOSPC}\]'):
            copy_entry(entry(file, of=snapshot(fork=fork)), disk, set())
        assert files_below(disk) == []
        assert not list(disk.rglob('.*'))


def test_copy_that_cannot_take_its_place_leaves_no_sidecar(source, dest):
    file = make(source / 'file')
    os.setxattr(file, 'user.note', b'n')
    folder(dest / 'Host/latest/HD/file')
    with pytest.raises(IsADirectoryError):
        copy_entry(entry(file), dest, set())
    assert files_below(dest) == []
    assert not list(dest.rglob('.*'))


def test_what_is_not_a_file_folder_or_symlink_is_refused(source, dest):
    os.mkfifo(source / 'pipe')
    with pytest.raises(OSError, match='cannot be copied'):
        copy_entry(entry(source / 'pipe'), dest, set())
    assert not dest.exists()


def test_entry_with_an_error_raises_it_without_touching_the_source(source, dest):
    broken = entry(source / 'absent')
    broken.error = OSError(errno.EIO, 'unreadable')
    with pytest.raises(OSError, match='unreadable'):
        copy_entry(broken, dest, set())
    assert not dest.exists()
