#!/usr/bin/env python3
"""Regenerates tests/fixtures on macOS. The expected hashes are what macOS itself reads back."""

import ctypes
import getpass
import hashlib
import json
import os
import pwd
import random
import shutil
import socket
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
PASSWORD = b'test-pass'
BUNDLES = {
    'hfs-aes128.sparsebundle': ('Journaled HFS+', 'AES-128'),
    'hfs-aes256.sparsebundle': ('Journaled HFS+', 'AES-256'),
    'apfs-aes256.sparsebundle': ('APFS', 'AES-256'),
}
RSRC = '/..namedfork/rsrc'


def hdiutil(*args, password=None):
    if password:
        args = (*args, '-stdinpass')
    subprocess.run(['hdiutil', *args], input=password, stdout=subprocess.DEVNULL, check=True)


@contextmanager
def attached(image, password=None):
    with tempfile.TemporaryDirectory() as mount:
        hdiutil('attach', image, '-nobrowse', '-mountpoint', mount, password=password)
        try:
            yield Path(mount)
        finally:
            hdiutil('detach', mount)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def numbered_lines():
    generator = random.Random(1)
    return b''.join(b'line %d %d\n' % (i, generator.randrange(100)) for i in range(60000))


def ditto(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['ditto', '--hfsCompression', source, target], check=True)


def compress(source, target):
    ditto(source, target)
    if not target.stat().st_flags & stat.UF_COMPRESSED:
        raise RuntimeError(f'ditto did not compress {target.name}')


def fill_plain(root):
    plain = root / 'plain'
    write(plain / 'small.txt', b'hello compressed world\n' * 40)
    write(plain / 'big.txt', numbered_lines())
    write(plain / 'rsrconly', b'')
    Path(f'{plain}/rsrconly{RSRC}').write_bytes(b'FONTDATA' * 500)
    write(plain / 'with\ttab', b'tab')
    write(plain / 'with\nnewline', b'nl')
    write(plain / (chr(228) * 120), b'long')
    write(plain / 'linked_a', b'hardlinked content')
    os.link(plain / 'linked_a', plain / 'linked_b')


def fill_hfs(root):
    fill_plain(root)
    # ditto leaves files this small uncompressed; inline.txt is large enough, and stays within the attribute
    write(root / 'plain/inline.txt', b'hello compressed world\n' * 1000)
    ditto(root / 'plain/small.txt', root / 'comp/ditto/small.txt')
    for name in ('inline.txt', 'big.txt'):
        compress(root / 'plain' / name, root / 'comp/ditto' / name)

    host = root / 'Backups.backupdb/Host'
    older = host / '2026-01-01-000000/HD'
    newer = host / '2026-02-01-000000/HD'
    write(older / 'gone.txt', b'removed later\n')
    write(older / 'dir/inside.txt', b'from directory hard link')
    write(older / 'dir/bigrsrc', b'has a large resource fork')
    Path(f'{older}/dir/bigrsrc{RSRC}').write_bytes(random.Random(2).randbytes(200 * 1024))
    newer.mkdir(parents=True)
    # os.link() refuses directories, the system call does not on HFS+
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.link(os.fsencode(older / 'dir'), os.fsencode(newer / 'dir')):
        raise OSError(ctypes.get_errno(), 'directory hard link failed')
    # what an interrupted backup and Time Machine's link to the newest one look like
    write(host / '2026-03-01-000000.inProgress/HD/partial.txt', b'incomplete\n')
    (host / 'Latest').symlink_to('2026-02-01-000000')


def fill_case_sensitive(root):
    volume = root / 'Backups.backupdb/Host/2026-01-01-000000/HD'
    write(volume / 'name', b'lower\n')
    write(volume / 'Name', b'upper\n')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hashes(root):
    result = {}
    for folder, folders, files in os.walk(root):
        folders[:] = [name for name in folders if not name.startswith('.')]
        for name in files:
            if name.startswith('.'):
                continue
            path = Path(folder, name)
            relative = path.relative_to(root).as_posix()
            result[relative] = digest(path)
            fork = Path(f'{path}{RSRC}')
            if fork.exists() and fork.stat().st_size:
                result[relative + RSRC] = digest(fork)
    return dict(sorted(result.items()))


def fill_image(image, fill, password=None):
    with attached(image, password) as root:
        fill(root)
        expected = hashes(root)
        shutil.rmtree(root / '.fseventsd', ignore_errors=True)
    return expected


def personal_names():
    user = pwd.getpwuid(os.getuid())
    names = {getpass.getuser(), socket.gethostname().split('.')[0], *user.pw_gecos.split(',')[0].split()}
    for key in ('ComputerName', 'LocalHostName'):
        names.add(subprocess.run(['scutil', '--get', key], capture_output=True, text=True).stdout.strip())
    return {name for name in names if len(name) > 2}


def raw_device(image, password=None):
    """The decrypted content of the whole image."""
    args = ['hdiutil', 'attach', image, '-nomount', '-readonly']
    if password:
        args.append('-stdinpass')
    output = subprocess.run(args, input=password, capture_output=True, check=True).stdout
    device = output.split()[0].decode()
    try:
        # raw devices only take whole blocks
        with open(device.replace('/dev/', '/dev/r'), 'rb', buffering=0) as raw:
            return b''.join(iter(lambda: raw.read(1 << 20), b''))
    finally:
        hdiutil('detach', device)


def check_anonymous(image, password=None):
    """Searches the decrypted volume and the image's own files for user and host names."""
    files = [path for path in image.rglob('*') if path.is_file()] if image.is_dir() else []
    data = b''.join([raw_device(image, password), *(path.read_bytes() for path in files)]).lower()
    for name in personal_names():
        for encoding in ('utf-8', 'utf-16-le', 'utf-16-be'):
            if name.lower().encode(encoding) in data:
                raise RuntimeError(f'{image.name} contains a personal name ({encoding})')


def main():
    shutil.rmtree(FIXTURES, ignore_errors=True)
    FIXTURES.mkdir()
    expected = {}

    for name, (filesystem, encryption) in BUNDLES.items():
        image = FIXTURES / name
        hdiutil('create', '-type', 'SPARSEBUNDLE', '-size', '32m', '-fs', filesystem, '-volname', 'Fixture',
                '-encryption', encryption, '-imagekey', 'sparse-band-size=2048', image, password=PASSWORD)
        fill = fill_plain if filesystem == 'APFS' else fill_hfs
        expected[name] = fill_image(image, fill, PASSWORD)
        check_anonymous(image, PASSWORD)

    image = FIXTURES / 'lzvn.dmg'
    hdiutil('create', '-size', '4m', '-layout', 'NONE', '-fs', 'HFS+', '-volname', 'Fixture', image)

    def fill_lzvn(root):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, 'repro.txt')
            source.write_bytes(numbered_lines())
            compress(source, root / 'repro.txt')

    expected[image.name] = fill_image(image, fill_lzvn)
    check_anonymous(image)

    image = FIXTURES / 'case-sensitive.dmg'
    hdiutil('create', '-size', '4m', '-layout', 'NONE', '-fs', 'Case-sensitive HFS+', '-volname', 'Fixture', image)
    expected[image.name] = fill_image(image, fill_case_sensitive)
    check_anonymous(image)

    (FIXTURES / 'expected.json').write_text(json.dumps(expected, indent=2) + '\n')


if __name__ == '__main__':
    main()
