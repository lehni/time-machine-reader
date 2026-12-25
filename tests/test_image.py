import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tmreader import image as image_module
from tmreader.image import serve
from tmreader.partition import find_partition
from tmreader.unlock import Bundle

FIXTURES = Path(__file__).parent / 'fixtures'


def open_fixture(name):
    bundle = Bundle(FIXTURES / f'{name}.sparsebundle', 'test-pass')
    return bundle, find_partition(bundle.read)


def read_at(path, offset, length):
    with open(path, 'rb') as file:
        file.seek(offset)
        return file.read(length)


@pytest.mark.parametrize('name', ['hfs-aes128', 'hfs-aes256'])
def test_serves_the_hfs_volume(name):
    with serve(*open_fixture(name)) as path:
        assert read_at(path, 1024, 2) in (b'H+', b'HX')


def test_serves_the_apfs_container():
    with serve(*open_fixture('apfs-aes256')) as path:
        assert read_at(path, 32, 4) == b'NXSB'


def test_served_file_holds_only_the_partition():
    bundle, partition = open_fixture('hfs-aes256')
    with serve(bundle, partition) as path:
        assert path.stat().st_size == partition.size
        end = partition.offset + partition.size
        assert read_at(path, partition.size - 4096, 8192) == bundle.read(end - 4096, 4096)


def test_served_file_cannot_be_written():
    with serve(*open_fixture('hfs-aes128')) as path:
        with pytest.raises(OSError):
            open(path, 'r+b')


@pytest.mark.parametrize('error', [None, KeyError])
def test_mount_is_gone_after_the_block(error):
    try:
        with serve(*open_fixture('hfs-aes128')) as path:
            assert os.path.ismount(path.parent)
            if error:
                raise error
    except KeyError:
        pass
    assert not path.parent.exists()
    assert str(path.parent) not in Path('/proc/mounts').read_text()


def test_mount_is_removed_while_the_file_is_still_open():
    with serve(*open_fixture('hfs-aes128')) as path:
        file = open(path, 'rb')
    assert str(path.parent) not in Path('/proc/mounts').read_text()
    # nothing serves the file any more, which closing it reports
    with pytest.raises(OSError):
        file.close()


def test_mount_that_hangs_is_given_up(monkeypatch):
    mounts = Path('/proc/mounts').read_text()
    # nothing makes FUSE hang on demand
    monkeypatch.setattr(image_module, '_mount', lambda *_: time.sleep(20))
    monkeypatch.setattr(image_module, 'MOUNT_TIMEOUT', 0.1)
    with pytest.raises(RuntimeError, match='not mounted within'):
        with serve(*open_fixture('hfs-aes128')):
            pass
    assert Path('/proc/mounts').read_text() == mounts


@pytest.mark.parametrize('number', [signal.SIGINT, signal.SIGTERM])
def test_signal_during_the_unmount_does_not_prevent_it(tmp_path, monkeypatch, number):
    # sends the signal at exactly this moment
    program = tmp_path / 'fusermount'
    program.write_text(f'#!/bin/sh\nkill -{int(number)} $PPID\nsleep 0.1\nexec {shutil.which("fusermount")} "$@"\n')
    program.chmod(0o755)
    handler = signal.signal(number, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt), serve(*open_fixture('hfs-aes128')) as path:
            monkeypatch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    finally:
        signal.signal(number, handler)
    assert not path.parent.exists()


def test_failed_unmount_is_reported(tmp_path, monkeypatch, caplog):
    program = tmp_path / 'fusermount'
    program.write_text('#!/bin/sh\necho no permission >&2\nexit 1\n')
    program.chmod(0o755)
    with monkeypatch.context() as patch:
        with serve(*open_fixture('hfs-aes128')) as path:
            patch.setenv('PATH', f'{tmp_path}:{os.environ["PATH"]}')
    subprocess.run(['fusermount', '-u', '-z', path.parent], check=True)
    path.parent.rmdir()
    message, = caplog.messages
    assert str(path.parent) in message and 'no permission' in message
