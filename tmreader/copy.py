"""Copy the files, folders and symlinks of the snapshots to the destination."""

import errno
import hashlib
import os
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from itertools import count
from pathlib import Path

from tmreader.appledouble import pack
from tmreader.readers import read_apfs_xattr
from tmreader.walk import Entry

# the folders to write into, and what they can hold
TEMPORARY_PREFIX = '.tm-reader-'
TEMPORARY_COPY, TEMPORARY_SIDECAR = 'copy', 'sidecar'
# what a name can have, so that the `._` of its sidecar still fits
NAME_LIMIT = 255 - len('._')
# how the file system stores compression and symlinks, ACLs and HFS+ links, the bookkeeping of
# Time Machine, what macOS notes about the program that wrote a file, and what hfsfuse adds of its own
SKIPPED_XATTRS = 'com.apple.decmpfs', 'com.apple.fs.symlink', 'com.apple.provenance'
SKIPPED_XATTR_PREFIXES = 'com.apple.system.', 'com.apple.timemachine.private.', 'hfsfuse.'


def reserve(entry: Entry, dest: Path, taken: set[str]) -> Path:
    """Choose the path `dest/machine/section/volume/relpath` for the copy of an entry.

    `taken` collects the paths chosen so far, so that no copy replaces another one: an empty set
    for the first entry, then the same one for all. A path that is taken, also by a name that only
    differs in case or normalization, or a name that is too long, gets a hash suffix. The same
    entries in the same order get the same paths, so reserve those that are not copied too.
    """
    kind = _status(entry).st_mode
    originals = [entry.snapshot.machine, entry.section, entry.volume, *entry.relpath.split('/')]
    names = [_folder_name(originals[0]), originals[1], _folder_name(originals[2]), *originals[3:]]
    path = dest
    for depth, name in enumerate(names, 1):
        is_folder = depth < len(names) or stat.S_ISDIR(kind)
        # what tells apart the folders of the source, to find the path of one again
        original = '\0'.join(originals[:depth]) if is_folder else None
        path = _claim(path, name, original, is_folder or _has_xattrs(entry), taken)
    return path


def copy_entry(entry: Entry, path: Path) -> Path:
    """Copy an entry to the path that `reserve()` chose for it, and return that path.

    Metadata goes into a `._` file next to it. On failure, no partial or temporary file remains.
    """
    status = _status(entry)
    is_folder, is_link = stat.S_ISDIR(status.st_mode), stat.S_ISLNK(status.st_mode)
    # the copies belong to root, so nothing may run as their owner
    permissions = stat.S_IMODE(status.st_mode) & ~(stat.S_ISUID | stat.S_ISGID)
    metadata = pack_metadata(*read_metadata(entry))
    times = status.st_mtime_ns, status.st_mtime_ns
    _make_parents(path, depth=len(entry.relpath.split('/')) + 2)

    # refused before anything is written, as the sidecar there belongs to what is there
    if os.path.lexists(path) and _is_real_folder(path) != is_folder:
        code = errno.EEXIST if is_folder else errno.EISDIR
        raise OSError(code, 'something of another kind is in the way', str(path))

    sidecar = sidecar_path(path)
    with _keeping_mtime(path.parent), _temporary_folder(path.parent) as temporary:
        copy, new_sidecar = temporary / TEMPORARY_COPY, temporary / TEMPORARY_SIDECAR
        if is_link:
            os.symlink(os.readlink(entry.source), copy)
        elif not is_folder:
            shutil.copyfile(entry.source, copy)
            os.chmod(copy, permissions)
        if not is_folder:
            os.utime(copy, ns=times, follow_symlinks=False)
        try:
            if metadata is not None:
                new_sidecar.write_bytes(metadata)
                # those of a symlink mean nothing
                if not is_link:
                    os.chmod(new_sidecar, permissions | stat.S_IRUSR | stat.S_IWUSR)
                os.replace(new_sidecar, sidecar)
            if not is_folder:
                os.replace(copy, path)
            elif not path.exists():
                path.mkdir()
        except BaseException:
            # a sidecar must not stay without what it describes
            if metadata is not None and not os.path.lexists(path):
                sidecar.unlink(missing_ok=True)
            raise
        # left by an earlier copy; without attributes the name is not reserved for this path
        if metadata is None and (is_folder or _has_xattrs(entry)):
            sidecar.unlink(missing_ok=True)

    if is_folder:
        # it has to stay writable for what it holds
        os.chmod(path, permissions | stat.S_IRWXU)
        os.utime(path, ns=times)
    return path


def remove_leftovers(dest: Path, is_output: Callable[[Path], bool]) -> None:
    """Remove the temporary folders of runs that were killed, but no copies in folders with such a name."""
    for section in ('latest', 'deleted'):
        for root in dest.glob(f'*/{section}'):
            for parent, folders, _ in os.walk(root):
                for name in [name for name in folders if name.startswith(TEMPORARY_PREFIX)]:
                    path = Path(parent, name)
                    if _is_leftover(path, is_output):
                        folders.remove(name)
                        with _keeping_mtime(path.parent):
                            shutil.rmtree(path)


def _is_leftover(folder, is_output):
    """Whether a folder holds nothing but what `copy_entry()` writes into a temporary one."""
    if not _is_real_folder(folder) or is_output(folder):
        return False
    return all(
        path.name in (TEMPORARY_COPY, TEMPORARY_SIDECAR) and not _is_real_folder(path) and not is_output(path)
        for path in folder.iterdir()
    )


def written_paths(entry: Entry, path: Path) -> list[Path]:
    """What copying an entry to a path may replace or remove: that path, and its sidecar if it can have one."""
    can_have_sidecar = stat.S_ISDIR(_status(entry).st_mode) or _has_xattrs(entry)
    return [path, sidecar_path(path)] if can_have_sidecar else [path]


def _status(entry):
    if entry.error:
        raise entry.error
    status = entry.source.lstat()
    if stat.S_IFMT(status.st_mode) not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
        raise OSError(errno.EINVAL, 'cannot be copied, as it is no file, folder or symlink', str(entry.source))
    return status


def _folder_name(name):
    """The name of a machine or volume as one folder of the layout."""
    name = name.replace('/', ':')
    return '_' * max(len(name), 1) if name in ('', '.', '..') else name


def _make_parents(path, depth):
    """Make the folders that hold a path, `depth` of them below the destination."""
    path.parents[depth].mkdir(parents=True, exist_ok=True)
    for folder in reversed(path.parents[:depth]):
        # mkdir() refuses a symlink, which nothing may be written through
        if not _is_real_folder(folder):
            with _keeping_mtime(folder.parent):
                folder.mkdir()


def _is_real_folder(path):
    return path.is_dir() and not path.is_symlink()


def _xattrs(entry):
    """The names of the attributes to preserve, as `(name, name without the prefix)`."""
    for name in os.listxattr(entry.source, follow_symlinks=False):
        plain = name.removeprefix(entry.snapshot.xattr_prefix)
        if plain not in SKIPPED_XATTRS and not plain.startswith(SKIPPED_XATTR_PREFIXES):
            yield name, plain


def _has_xattrs(entry):
    """Whether the entry can have metadata, as a resource fork is listed too."""
    return any(_xattrs(entry))


def read_metadata(entry: Entry) -> tuple[bytes, bytes, dict[str, bytes]]:
    """The Finder info, the resource fork and the other attributes to preserve."""
    snapshot = entry.snapshot
    finder_info = b''
    xattrs = {}
    for name, plain in _xattrs(entry):
        # read_fork() knows whether it is a fork or only compressed content
        if plain == 'com.apple.ResourceFork':
            continue
        try:
            value = os.getxattr(entry.source, name, follow_symlinks=False)
        except OSError as exception:
            # apfs-fuse gives longer ones in slices, hfsfuse not at all
            if exception.errno != errno.E2BIG or snapshot.fs != 'apfs':
                raise
            value = read_apfs_xattr(entry.source, name)
        if plain == 'com.apple.FinderInfo':
            finder_info = value
        else:
            xattrs[plain] = value
    return finder_info, snapshot.read_fork(entry.source), xattrs


def pack_metadata(finder_info: bytes, resource_fork: bytes, xattrs: dict[str, bytes]) -> bytes | None:
    """The content of the `._` file of an entry, or None if it needs none."""
    if finder_info or resource_fork or xattrs:
        return pack(finder_info, resource_fork, xattrs)


def _claim(parent, name, original, has_sidecar, taken):
    """Choose the path for a name, and reserve it and that of its sidecar.

    A folder, which has an `original`, keeps the path that it got first. It has to reserve its
    sidecar even without metadata, so that every lookup passes over the same candidates.
    """
    for candidate in _candidates(name):
        path = parent / candidate
        # no path holds a NUL, so this cannot be mistaken for a reserved one
        folder = None if original is None else f'{original}\0{path_key(path)}'
        if folder in taken:
            break
        if path_key(path) not in taken and not (has_sidecar and path_key(sidecar_path(path)) in taken):
            break
    taken.add(path_key(path))
    if folder:
        taken.add(folder)
    if has_sidecar:
        taken.add(path_key(sidecar_path(path)))
    return path


def _candidates(name):
    """The name itself if it is short enough, then shortened ones with a hash suffix."""
    if len(os.fsencode(name)) <= NAME_LIMIT:
        yield name
    stem = name
    while len(os.fsencode(stem)) > NAME_LIMIT - len('~12345678'):
        stem = stem[:-1]
    for number in count(1):
        # of the whole name, as different ones can be cut to the same stem
        hashed = name if number == 1 else f'{name}/{number}'
        yield f'{stem}~{hashlib.sha256(os.fsencode(hashed)).hexdigest()[:8]}'


def path_key(path: Path | str) -> str:
    """What two paths share if a destination could take them for the same."""
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', str(path)).casefold())


def sidecar_path(path: Path) -> Path:
    return path.with_name(f'._{path.name}')


@contextmanager
def _temporary_folder(parent):
    """A folder to write into, whose content is complete once it is moved out of it."""
    with tempfile.TemporaryDirectory(prefix=TEMPORARY_PREFIX, dir=parent) as folder:
        yield Path(folder)


@contextmanager
def _keeping_mtime(folder):
    """Writing into a folder must not change the time it got from its original."""
    status = folder.stat()
    try:
        yield
    finally:
        os.utime(folder, ns=(status.st_atime_ns, status.st_mtime_ns))
