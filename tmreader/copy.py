"""Copy the files, folders and symlinks of the snapshots to the destination."""

import errno
import hashlib
import os
import shutil
import stat
import tempfile
import unicodedata
from contextlib import contextmanager
from itertools import count
from pathlib import Path

from tmreader.appledouble import pack
from tmreader.readers import read_apfs_xattr
from tmreader.walk import Entry

# what a name can have, so that the `._` of its sidecar still fits
NAME_LIMIT = 255 - len('._')
# how the file system stores forks, compression and symlinks, ACLs and HFS+ links, and what
# hfsfuse adds of its own
SKIPPED_XATTRS = 'com.apple.ResourceFork', 'com.apple.decmpfs', 'com.apple.fs.symlink'
SKIPPED_XATTR_PREFIXES = 'com.apple.system.', 'hfsfuse.'


def copy_entry(entry: Entry, dest: Path, taken: set[str]) -> Path:
    """Copy an entry to `dest/machine/section/volume/relpath` and return the path of the copy.

    Metadata goes into a `._` file next to it. `taken` collects what this run has written, so that
    no copy replaces another one: an empty set for the first entry, then the same one for all. A
    path that is taken, also by a name that only differs in case or normalization, or a name that
    is too long, gets a hash suffix. On failure, no partial or temporary file remains.
    """
    if entry.error:
        raise entry.error
    status = entry.source.lstat()
    kind = stat.S_IFMT(status.st_mode)
    if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
        raise OSError(errno.EINVAL, 'cannot be copied, as it is no file, folder or symlink', str(entry.source))
    metadata = _read_metadata(entry)
    times = status.st_mtime_ns, status.st_mtime_ns

    names = [entry.snapshot.machine.replace('/', ':'), entry.section, entry.volume, *entry.relpath.split('/')]

    dest.mkdir(parents=True, exist_ok=True)
    parent = dest
    for depth, name in enumerate(names[:-1], 1):
        parent = _make_folder(parent, name, '/'.join(names[:depth]), False, taken)

    if kind == stat.S_IFDIR:
        out = _make_folder(parent, names[-1], '/'.join(names), metadata is not None, taken)
        with _keeping_mtime(parent):
            if metadata is not None:
                with _temporary_folder(parent) as temporary:
                    (temporary / 'sidecar').write_bytes(metadata)
                    os.replace(temporary / 'sidecar', _sidecar(out))
        # it has to stay writable for what it holds
        os.chmod(out, stat.S_IMODE(status.st_mode) | stat.S_IRWXU)
        os.utime(out, ns=times)
        return out

    out = _claim(parent, names[-1], None, metadata is not None, taken)
    with _keeping_mtime(parent), _temporary_folder(parent) as temporary:
        copy = temporary / 'copy'
        if kind == stat.S_IFLNK:
            os.symlink(os.readlink(entry.source), copy)
        else:
            shutil.copyfile(entry.source, copy)
            os.chmod(copy, stat.S_IMODE(status.st_mode))
        os.utime(copy, ns=times, follow_symlinks=False)
        if metadata is None:
            os.replace(copy, out)
        else:
            (temporary / 'sidecar').write_bytes(metadata)
            os.replace(temporary / 'sidecar', _sidecar(out))
            try:
                os.replace(copy, out)
            except OSError:
                _sidecar(out).unlink()
                raise
    return out


def _read_metadata(entry):
    """The content of the `._` file of an entry, or None if it has no metadata."""
    snapshot = entry.snapshot
    finder_info = b''
    xattrs = {}
    for name in os.listxattr(entry.source, follow_symlinks=False):
        plain = name.removeprefix(snapshot.xattr_prefix)
        if plain in SKIPPED_XATTRS or plain.startswith(SKIPPED_XATTR_PREFIXES):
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
    resource_fork = snapshot.read_fork(entry.source)
    if finder_info or resource_fork or xattrs:
        return pack(finder_info, resource_fork, xattrs)


def _make_folder(parent, name, original, has_sidecar, taken):
    path = _claim(parent, name, original, has_sidecar, taken)
    # mkdir() refuses a symlink, which nothing may be written through
    if path.is_symlink() or not path.is_dir():
        with _keeping_mtime(parent):
            path.mkdir()
    return path


def _claim(parent, name, original, has_sidecar, taken):
    """Choose the path for a name, and reserve it and that of its sidecar.

    A folder, which has an `original`, keeps the path that it got first.
    """
    for candidate in _candidates(name):
        path = parent / candidate
        # no path holds a NUL, so this cannot be mistaken for a reserved one
        folder = None if original is None else f'{original}\0{_key(path)}'
        if folder in taken:
            break
        if _key(path) not in taken and not (has_sidecar and _key(_sidecar(path)) in taken):
            break
    taken.add(_key(path))
    if folder:
        taken.add(folder)
    if has_sidecar:
        taken.add(_key(_sidecar(path)))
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


def _key(path):
    """What two paths share if a destination could take them for the same."""
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', str(path)).casefold())


def _sidecar(path):
    return path.with_name(f'._{path.name}')


@contextmanager
def _temporary_folder(parent):
    """A folder to write into, whose content is complete once it is moved out of it."""
    with tempfile.TemporaryDirectory(prefix='.tm-reader-', dir=parent) as folder:
        yield Path(folder)


@contextmanager
def _keeping_mtime(folder):
    """Writing into a folder must not change the time it got from its original."""
    status = folder.stat()
    try:
        yield
    finally:
        os.utime(folder, ns=(status.st_atime_ns, status.st_mtime_ns))
