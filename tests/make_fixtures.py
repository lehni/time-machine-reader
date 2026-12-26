#!/usr/bin/env python3
"""Regenerates tests/fixtures on macOS. The expected hashes are what macOS itself reads back."""

import ctypes
import getpass
import hashlib
import json
import os
import pwd
import random
import plistlib
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import zlib
from contextlib import contextmanager
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
PASSWORD = b'test-pass'
BUNDLES = {
    'hfs-aes128.sparsebundle': ('Journaled HFS+', 'AES-128'),
    'hfs-aes256.sparsebundle': ('Journaled HFS+', 'AES-256'),
    'apfs-aes256.sparsebundle': ('APFS', 'AES-256'),
}
COMPRESSED_IMAGES = {'compressed-hfs.dmg': 'HFS+', 'compressed-apfs.dmg': 'APFS'}
RSRC = '/..namedfork/rsrc'
# the option of setxattr() that gives access to the attributes of compressed files
XATTR_SHOWCOMPRESSION = 0x20
# the algorithms of libcompression; its headers do not have LZVN
COMPRESSION_LZVN, COMPRESSION_LZFSE = 0x900, 0x801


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


@contextmanager
def attached_with_encrypted_volume(image):
    """Replaces the volume of an image by one that APFS itself encrypts."""
    attach = ['hdiutil', 'attach', image, '-nobrowse', '-nomount', '-plist']
    entities = plistlib.loads(subprocess.run(attach, capture_output=True, check=True).stdout)['system-entities']
    devices = {entity['content-hint'].split('-')[0]: entity['dev-entry'] for entity in entities}
    container, volume = devices['EF57347C'], devices['41504653']

    def apfs(*args):
        subprocess.run(['diskutil', 'quiet', 'apfs', *args], input=PASSWORD, check=True)

    try:
        apfs('deleteVolume', volume)
        # the new volume takes the place of the deleted one
        apfs('addVolume', container, 'APFS', 'Fixture', '-stdinpassphrase', '-nomount')
        apfs('unlockVolume', volume, '-stdinpassphrase')
        info = subprocess.run(['diskutil', 'info', '-plist', volume], capture_output=True, check=True).stdout
        yield Path(plistlib.loads(info)['MountPoint'])
    finally:
        hdiutil('detach', devices['GUID_partition_scheme'])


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


def set_attribute(path, name, value):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    if libc.setxattr(os.fsencode(path), name.encode(), value, len(value), 0, XATTR_SHOWCOMPRESSION):
        raise OSError(ctypes.get_errno(), f'setting {name} failed')


def craft_compressed(path, data, kind):
    """Writes a file of a compression type that ditto does not produce there.

    The odd types keep the data in the attribute, the even ones in the resource fork.
    """
    write(path, b'')
    header = struct.pack('<4sIQ', b'fpmc', kind, len(data))
    if kind % 2:
        set_attribute(path, 'com.apple.decmpfs', header + encode(kind, data))
    else:
        blocks = [encode(kind, data[start:start + 65536]) for start in range(0, len(data), 65536)]
        fork = zlib_fork(blocks) if kind == 4 else plain_fork(blocks)
        set_attribute(path, 'com.apple.ResourceFork', fork)
        set_attribute(path, 'com.apple.decmpfs', header)
    os.chflags(path, stat.UF_COMPRESSED)
    if path.read_bytes() != data:
        raise RuntimeError(f'macOS does not read back {path.name}')


def encode(kind, data):
    """Compresses a block, or marks it as raw if that does not make it smaller."""
    raw_marker = b'\xff'
    if kind in (3, 4):
        encoded = zlib.compress(data)
    elif kind in (7, 8):
        encoded, raw_marker = apple_encode(COMPRESSION_LZVN, data), b'\x06'
    else:
        encoded = apple_encode(COMPRESSION_LZFSE, data)
    return encoded if len(encoded) < len(data) else raw_marker + data


def apple_encode(algorithm, data):
    library = ctypes.CDLL('/usr/lib/libcompression.dylib')
    library.compression_encode_buffer.argtypes = [
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int,
    ]
    library.compression_encode_buffer.restype = ctypes.c_size_t
    buffer = ctypes.create_string_buffer(2 * len(data) + 4096)
    size = library.compression_encode_buffer(buffer, len(buffer), data, len(data), None, algorithm)
    if not size:
        raise RuntimeError('libcompression could not encode a block')
    return buffer.raw[:size]


def plain_fork(blocks):
    """The offsets of the compressed 64 KiB blocks and of their end, followed by the blocks."""
    offsets = [4 * (len(blocks) + 1)]
    for block in blocks:
        offsets.append(offsets[-1] + len(block))
    return struct.pack(f'<{len(offsets)}I', *offsets) + b''.join(blocks)


def zlib_fork(blocks):
    """A resource fork whose only resource is a table of the compressed 64 KiB blocks, followed by the blocks."""
    table = struct.pack('<I', len(blocks))
    offset = len(table) + 8 * len(blocks)
    for block in blocks:
        table += struct.pack('<II', offset, len(block))
        offset += len(block)
    content = table + b''.join(blocks)
    resource = struct.pack('>I', len(content)) + content
    resource_map = struct.pack('>24xHHH4sIQI', 28, 50, 0, b'cmpf', 10, 0x0001ffff00000000, 0)
    header = struct.pack('>4I', 256, 256 + len(resource), len(resource), len(resource_map))
    return header.ljust(256, b'\0') + resource + resource_map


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


def craft_sparse(path):
    """Writes a file with a hole in the middle and one at the end."""
    with open(path, 'wb') as file:
        file.write(b'start' * 10000)
        # APFS only leaves out large holes
        file.seek(20 << 20)
        file.write(b'middle')
        file.truncate(24 << 20)
    if path.stat().st_blocks * 512 >= path.stat().st_size:
        raise RuntimeError(f'{path.name} is not sparse')


def fill_apfs(root):
    fill_plain(root)
    write(root / 'plain/bigrsrc', b'has a large resource fork')
    Path(f'{root}/plain/bigrsrc{RSRC}').write_bytes(random.Random(2).randbytes(200 * 1024))
    craft_sparse(root / 'plain/sparse')
    craft_compressed(root / 'comp/attribute.txt', b'hello compressed world\n' * 1000, kind=3)
    craft_compressed(root / 'comp/fork.txt', numbered_lines(), kind=4)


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


def fill_compressed(root):
    """Files of each compression type, also with blocks that do not get smaller."""
    lines = numbered_lines()
    noise = random.Random(3).randbytes(65536)
    mixed = lines[:65536] + noise + lines[65536:90000]
    for kind in (3, 7, 11):
        craft_compressed(root / f'type{kind}', b'hello compressed world\n' * 1000, kind)
        craft_compressed(root / f'type{kind}-raw', noise[:200], kind)
    for kind in (4, 8, 12):
        craft_compressed(root / f'type{kind}', mixed, kind)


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


def fill_image(attachment, fill):
    with attachment as root:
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


def make_compressed(name, filesystem):
    image = FIXTURES / name
    hdiutil('create', '-size', '4m', '-layout', 'NONE', '-fs', filesystem, '-volname', 'Fixture', image)
    expected = fill_image(attached(image), fill_compressed)
    check_anonymous(image)
    return expected


def main():
    shutil.rmtree(FIXTURES, ignore_errors=True)
    FIXTURES.mkdir()
    expected = {}

    for name, (filesystem, encryption) in BUNDLES.items():
        image = FIXTURES / name
        hdiutil('create', '-type', 'SPARSEBUNDLE', '-size', '32m', '-fs', filesystem, '-volname', 'Fixture',
                '-encryption', encryption, '-imagekey', 'sparse-band-size=2048', image, password=PASSWORD)
        fill = fill_apfs if filesystem == 'APFS' else fill_hfs
        expected[name] = fill_image(attached(image, PASSWORD), fill)
        check_anonymous(image, PASSWORD)

    image = FIXTURES / 'apfs-encrypted-volume.sparsebundle'
    hdiutil('create', '-type', 'SPARSEBUNDLE', '-size', '32m', '-fs', 'APFS', '-volname', 'Fixture',
            '-imagekey', 'sparse-band-size=2048', image)
    expected[image.name] = fill_image(attached_with_encrypted_volume(image), fill_plain)
    check_anonymous(image)

    image = FIXTURES / 'lzvn.dmg'
    hdiutil('create', '-size', '4m', '-layout', 'NONE', '-fs', 'HFS+', '-volname', 'Fixture', image)

    def fill_lzvn(root):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, 'repro.txt')
            source.write_bytes(numbered_lines())
            compress(source, root / 'repro.txt')
        # a length at which LZVN output is wrong with no or little room to spare, in the attribute and in the fork
        for name, kind in (('inline.txt', 7), ('fork.txt', 8)):
            craft_compressed(root / name, numbered_lines()[:2038], kind)

    expected[image.name] = fill_image(attached(image), fill_lzvn)
    check_anonymous(image)

    image = FIXTURES / 'case-sensitive.dmg'
    hdiutil('create', '-size', '4m', '-layout', 'NONE', '-fs', 'Case-sensitive HFS+', '-volname', 'Fixture', image)
    expected[image.name] = fill_image(attached(image), fill_case_sensitive)
    check_anonymous(image)

    for name, filesystem in COMPRESSED_IMAGES.items():
        expected[name] = make_compressed(name, filesystem)

    (FIXTURES / 'expected.json').write_text(json.dumps(expected, indent=2) + '\n')


if __name__ == '__main__':
    main()
