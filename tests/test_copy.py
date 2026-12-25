import errno
import os
import stat
import subprocess
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import pytest

from appledouble_reader import unpack
from tmreader.copy import copy_entry, reserve
from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.readers import Snapshot, hfs_snapshots, mount_apfs, read_apfs_fork, read_apfs_xattr
from tmreader.unlock import Bundle
from tmreader.walk import Entry

FIXTURES = Path(__file__).parent / 'fixtures'
FINDER_INFO = b'TEXTttxt' + bytes(24)


def snapshot(fs='hfs', prefix='user.', fork=b'', machine='Host'):
    return Snapshot(fs, machine, '1', {}, True, prefix, lambda path: fork)


def entry(source, relpath=None, of=None, volume='HD'):
    return Entry('latest', volume, relpath or source.name, source, of or snapshot())


def make(path, content=b'data'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def folder(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


def copy(item, dest, taken):
    return copy_entry(item, reserve(item, dest, taken))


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
    out = copy(entry(file, 'a/file'), dest, set())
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
    out = copy(entry(inner), dest, taken)
    copy(entry(file, 'dir/file'), dest, taken)
    copy(entry(sub, 'dir/sub'), dest, taken)
    assert out.stat().st_mtime_ns == 5_000
    assert stat.S_IMODE(out.stat().st_mode) == 0o750


def test_symlink_stays_a_symlink(source, dest):
    link = source / 'link'
    link.symlink_to('/nowhere/else')
    os.utime(link, ns=(1, 7_000), follow_symlinks=False)
    out = copy(entry(link), dest, set())
    assert os.readlink(out) == '/nowhere/else'
    assert out.lstat().st_mtime_ns == 7_000


def test_resource_fork_of_a_file_with_an_empty_data_fork_round_trips(dest):
    bundle = Bundle(FIXTURES / 'hfs-aes256.sparsebundle', 'test-pass')
    with serve(bundle, find_partition(bundle.read)) as image:
        for of in hfs_snapshots(image):
            file = of.volumes['HD'].parents[3] / 'plain/rsrconly'
            out = copy(entry(file, of=of), dest, set())
            break
    assert out.read_bytes() == b''
    finder_info, fork, xattrs = unpack(out.with_name('._rsrconly').read_bytes())
    assert (finder_info, fork) == (bytes(32), b'FONTDATA' * 500)
    # neither the fork as an attribute, nor what macOS and hfsfuse add of their own
    assert xattrs == {}


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_attributes_and_finder_info_go_into_the_sidecar(source, dest, kind):
    path = make(source / 'item') if kind == 'file' else folder(source / 'item')
    os.setxattr(path, 'user.com.apple.FinderInfo', FINDER_INFO)
    os.setxattr(path, 'user.com.apple.quarantine', b'q')
    for name in ('com.apple.decmpfs', 'com.apple.ResourceFork', 'com.apple.fs.symlink', 'com.apple.provenance',
                 'com.apple.system.Security', 'com.apple.timemachine.private.directorycompletiondate',
                 'hfsfuse.record.date_created'):
        os.setxattr(path, f'user.{name}', b'internal')
    out = copy(entry(path), dest, set())
    assert unpack(out.with_name('._item').read_bytes()) == (FINDER_INFO, b'', {'com.apple.quarantine': b'q'})


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_copy_never_runs_as_its_owner(source, dest, kind):
    path = make(source / 'item') if kind == 'file' else folder(source / 'item')
    path.chmod(0o6755)
    out = copy(entry(path), dest, set())
    assert stat.S_IMODE(out.stat().st_mode) == 0o755


@pytest.mark.parametrize('kind, mode, expected', [
    ('file', 0o600, 0o600),
    ('file', 0o440, 0o640),
    ('file', 0o4755, 0o755),
    ('folder', 0o700, 0o700),
])
def test_sidecar_has_the_permissions_of_what_it_describes(source, dest, kind, mode, expected):
    path = make(source / 'item') if kind == 'file' else folder(source / 'item')
    os.setxattr(path, 'user.note', b'n')
    path.chmod(mode)
    out = copy(entry(path), dest, set())
    assert stat.S_IMODE(out.with_name('._item').stat().st_mode) == expected


def test_sidecar_of_a_symlink_is_not_writable_by_all(source, dest):
    link = source / 'link'
    link.symlink_to('nowhere')
    # Linux gives symlinks no other attributes
    os.setxattr(link, 'trusted.note', b'n', follow_symlinks=False)
    out = copy(entry(link), dest, set())
    assert stat.S_IMODE(out.with_name('._link').stat().st_mode) == 0o644


def test_attributes_of_the_file_system_alone_make_no_sidecar(source, dest):
    file = make(source / 'file')
    os.setxattr(file, 'user.hfsfuse.record.date_created', b'2026')
    copy(entry(file), dest, set())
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
    out = copy(entry(file, of=snapshot('apfs', prefix='')), dest, set())
    assert unpack(out.with_name('._file').read_bytes())[2] == {'user.long': b'a' * 65536 + b'b'}


def test_attribute_that_cannot_be_read_fails_the_copy(source, dest, monkeypatch):
    file = make(source / 'file')
    os.setxattr(file, 'user.long', b'-')
    too_long(monkeypatch, {})
    with pytest.raises(OSError, match=rf'\[Errno {errno.E2BIG}\]'):
        copy(entry(file), dest, set())
    assert not dest.exists()


@pytest.mark.parametrize('name', ['a' * 256, 'ä' * 200, 'b' * 254])
def test_long_name_is_shortened_and_leaves_room_for_the_sidecar(source, dest, name):
    file = make(source / 'file')
    os.setxattr(file, 'user.note', b'n')
    out = copy(entry(file, name), dest, set())
    assert len(os.fsencode(out.name)) <= 253
    assert out.name[0] == name[0] and out.name[-9] == '~'
    assert out.read_bytes() == b'data'
    assert out.with_name('._' + out.name).exists()


def test_long_folder_name_is_the_same_for_all_that_it_holds(source, dest):
    name = 'd' * 300
    taken = set()
    outer = copy(entry(folder(source / 'dir'), name), dest, taken)
    inner = copy(entry(make(source / 'file'), f'{name}/file'), dest, taken)
    assert inner.parent == outer


@pytest.mark.parametrize('first, second', [
    ('Name', 'name'),
    (unicodedata.normalize('NFC', 'ä'), unicodedata.normalize('NFD', 'ä')),
])
def test_names_that_differ_in_case_or_normalization_both_survive(source, dest, first, second):
    taken = set()
    outs = [copy(entry(make(source / str(i), name.encode()), name), dest, taken)
            for i, name in enumerate([first, second])]
    assert [out.read_bytes() for out in outs] == [first.encode(), second.encode()]
    assert outs[0].name == first
    assert outs[1].name.startswith(f'{second}~')


def test_folders_that_differ_in_case_keep_their_own_content(source, dest):
    file = make(source / 'file')
    taken = set()
    upper = copy(entry(folder(source / 'A'), 'Dir'), dest, taken)
    lower = copy(entry(folder(source / 'B'), 'dir'), dest, taken)
    assert upper != lower
    assert copy(entry(file, 'Dir/file'), dest, taken).parent == upper
    assert copy(entry(file, 'dir/file'), dest, taken).parent == lower


@pytest.mark.parametrize('other', ['file', 'symlink'])
def test_folder_and_another_kind_at_the_same_path_both_survive(source, tmp_path, dest, other):
    elsewhere = folder(tmp_path / 'elsewhere')
    first = source / 'first'
    if other == 'file':
        make(first)
    else:
        first.symlink_to(elsewhere)
    taken = set()
    kept = copy(entry(first, 'x'), dest, taken)
    renamed = copy(entry(folder(source / 'dir'), 'x'), dest, taken)
    child = copy(entry(make(source / 'child'), 'x/child'), dest, taken)
    assert child.parent == renamed != kept
    assert kept.is_symlink() if other == 'symlink' else kept.read_bytes() == b'data'
    assert not list(elsewhere.iterdir())


def test_each_further_file_at_a_taken_path_gets_its_own_name(source, dest):
    taken = set()
    outs = [copy(entry(folder(source / 'dir'), 'x'), dest, taken)]
    for i in range(2):
        outs.append(copy(entry(make(source / str(i), str(i).encode()), 'x'), dest, taken))
    assert len(set(outs)) == 3
    assert [out.read_bytes() for out in outs[1:]] == [b'0', b'1']


def test_sidecar_does_not_overwrite_a_file_of_that_name(source, dest):
    real = make(source / 'real', b'a file of its own')
    described = make(source / 'described')
    os.setxattr(described, 'user.note', b'n')
    taken = set()
    kept = copy(entry(real, '._file'), dest, taken)
    out = copy(entry(described, 'file'), dest, taken)
    assert kept.read_bytes() == b'a file of its own'
    assert unpack(out.with_name('._' + out.name).read_bytes())[2] == {'note': b'n'}


def test_file_of_the_name_of_a_sidecar_does_not_overwrite_it(source, dest):
    described = make(source / 'described')
    os.setxattr(described, 'user.note', b'n')
    taken = set()
    out = copy(entry(described, 'file'), dest, taken)
    real = copy(entry(make(source / 'real'), '._file'), dest, taken)
    assert real != out.with_name('._file')
    assert unpack(out.with_name('._file').read_bytes())[2] == {'note': b'n'}


def test_copying_again_replaces_the_earlier_copy(source, dest):
    file = make(source / 'file')
    file.chmod(0o400)
    first = copy(entry(file), dest, set())
    assert copy(entry(file), dest, set()) == first
    assert files_below(dest) == ['Host/latest/HD/file']


@pytest.mark.parametrize('content, fork', [(bytes(1 << 20), b''), (b'data', bytes(1 << 20))], ids=['data', 'fork'])
def test_full_disk_leaves_no_partial_file(source, tmp_path, content, fork):
    file = make(source / 'file', content)
    os.setxattr(file, 'user.com.apple.ResourceFork', b'-')
    with small_disk(tmp_path / 'disk') as disk:
        with pytest.raises(OSError, match=rf'\[Errno {errno.ENOSPC}\]'):
            copy(entry(file, of=snapshot(fork=fork)), disk, set())
        assert files_below(disk) == []
        assert not list(disk.rglob('.*'))


def test_file_is_refused_where_a_folder_is_and_leaves_its_sidecar(source, dest):
    file = make(source / 'file')
    os.setxattr(file, 'user.note', b'n')
    folder(dest / 'Host/latest/HD/file')
    make(dest / 'Host/latest/HD/._file', b'of the folder')
    with pytest.raises(IsADirectoryError):
        copy(entry(file), dest, set())
    assert files_below(dest) == ['Host/latest/HD/._file']
    assert (dest / 'Host/latest/HD/._file').read_bytes() == b'of the folder'
    assert not list(dest.rglob('.tm-reader-*'))


def test_folder_is_refused_where_a_file_is_and_leaves_its_sidecar(source, dest):
    described = folder(source / 'dir')
    os.setxattr(described, 'user.note', b'n')
    make(dest / 'Host/latest/HD/dir', b'a file')
    make(dest / 'Host/latest/HD/._dir', b'of the file')
    with pytest.raises(FileExistsError):
        copy(entry(described), dest, set())
    assert (dest / 'Host/latest/HD/._dir').read_bytes() == b'of the file'


def test_interrupted_copy_leaves_no_sidecar_without_its_file(source, dest, monkeypatch):
    file = make(source / 'file')
    os.setxattr(file, 'user.note', b'n')
    real = os.replace

    # stands in for Ctrl-C between the two renames, which cannot be timed
    def replace(origin, target):
        if Path(target).name == 'file':
            raise KeyboardInterrupt
        real(origin, target)

    monkeypatch.setattr(os, 'replace', replace)
    with pytest.raises(KeyboardInterrupt):
        copy(entry(file), dest, set())
    assert files_below(dest) == []


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_stale_sidecar_of_an_earlier_copy_is_removed(source, dest, kind):
    path = make(source / 'item') if kind == 'file' else folder(source / 'item')
    if kind == 'file':
        # as of a compressed file, whose fork is listed but only stores its content
        os.setxattr(path, 'user.com.apple.ResourceFork', b'-')
    make(dest / 'Host/latest/HD/._item', b'stale')
    out = copy(entry(path), dest, set())
    assert not out.with_name('._item').exists()


def test_file_without_metadata_leaves_a_file_of_the_name_of_its_sidecar(source, dest):
    taken = set()
    real = copy(entry(make(source / 'real', b'a file of its own'), '._file'), dest, taken)
    out = copy(entry(make(source / 'plain'), 'file'), dest, taken)
    assert out.name == 'file'
    assert real.read_bytes() == b'a file of its own'


@pytest.mark.parametrize('metadata', [False, True])
def test_folder_after_a_file_of_the_name_of_its_sidecar_keeps_its_content(source, dest, metadata):
    described = folder(source / 'dir')
    if metadata:
        os.setxattr(described, 'user.note', b'n')
    taken = set()
    real = copy(entry(make(source / 'real', b'a file of its own'), '._x'), dest, taken)
    out = copy(entry(described, 'x'), dest, taken)
    child = copy(entry(make(source / 'child'), 'x/child'), dest, taken)
    assert child.parent == out
    assert real.read_bytes() == b'a file of its own'
    assert sorted(path.name for path in real.parent.iterdir() if path.is_dir()) == [out.name]


@pytest.mark.parametrize('metadata', [False, True])
def test_file_of_the_name_of_the_sidecar_of_a_folder_is_renamed(source, dest, metadata):
    described = folder(source / 'dir')
    if metadata:
        os.setxattr(described, 'user.note', b'n')
    taken = set()
    out = copy(entry(described, 'x'), dest, taken)
    child = copy(entry(make(source / 'child'), 'x/child'), dest, taken)
    real = copy(entry(make(source / 'real', b'a file of its own'), '._x'), dest, taken)
    assert child.parent == out
    assert out.name == 'x' and real.name != '._x'
    assert real.read_bytes() == b'a file of its own'
    assert out.with_name('._x').exists() == metadata


def test_reserving_without_copying_gives_the_paths_of_a_copying_run(source, dest):
    described = make(source / 'described')
    os.setxattr(described, 'user.note', b'n')
    plain = make(source / 'plain')
    entries = [
        entry(plain, '._x'),
        entry(folder(source / 'dir'), 'x'),
        entry(plain, 'x/child'),
        entry(plain, 'x'),
        entry(described, 'y'),
        entry(described, 'Y'),
        entry(plain, '._y'),
    ]
    taken = set()
    copied = [copy(item, dest, taken) for item in entries]
    taken = set()
    assert [reserve(item, dest, taken) for item in entries] == copied
    assert len(set(copied)) == len(copied)


def test_reserving_writes_nothing(source, dest):
    reserve(entry(make(source / 'file'), 'a/file'), dest, set())
    assert not dest.exists()


@pytest.mark.parametrize('name', ['', '.', '..'])
def test_machine_and_volume_names_keep_the_layout(source, dest, name):
    item = entry(make(source / 'file'), of=snapshot(machine=name), volume=name)
    out = copy(item, dest, set())
    machine, section, volume, last = out.relative_to(dest).parts
    assert (section, last) == ('latest', 'file')
    assert '..' not in (machine, volume)
    assert out.read_bytes() == b'data'


def test_symlink_in_place_of_a_folder_of_the_destination_is_refused(source, tmp_path, dest):
    elsewhere = folder(tmp_path / 'elsewhere')
    folder(dest / 'Host/latest/HD')
    (dest / 'Host/latest/HD/a').symlink_to(elsewhere)
    with pytest.raises(FileExistsError):
        copy(entry(make(source / 'file'), 'a/file'), dest, set())
    assert not list(elsewhere.iterdir())


def test_full_disk_while_writing_the_sidecar_of_a_folder_leaves_nothing(source, tmp_path):
    described = folder(source / 'dir')
    os.setxattr(described, 'user.com.apple.ResourceFork', b'-')
    with small_disk(tmp_path / 'disk') as disk:
        with pytest.raises(OSError, match=rf'\[Errno {errno.ENOSPC}\]'):
            copy(entry(described, of=snapshot(fork=bytes(1 << 20))), disk, set())
        assert list((disk / 'Host/latest/HD').iterdir()) == []


def test_what_is_not_a_file_folder_or_symlink_is_refused(source, dest):
    os.mkfifo(source / 'pipe')
    with pytest.raises(OSError, match='cannot be copied'):
        copy(entry(source / 'pipe'), dest, set())
    assert not dest.exists()


def test_entry_with_an_error_raises_it_without_touching_the_source(source, dest):
    broken = entry(source / 'absent')
    broken.error = OSError(errno.EIO, 'unreadable')
    with pytest.raises(OSError, match='unreadable'):
        copy(broken, dest, set())
    assert not dest.exists()
