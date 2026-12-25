import hashlib
import io
import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tmreader import cli
from tmreader import extract as extract_module
from tmreader.verify import Result
from tmreader.walk import Entry, walk

FIXTURES = Path(__file__).parent / 'fixtures'
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())
HFS = FIXTURES / 'hfs-aes256.sparsebundle'
PASSWORD = 'test-pass'
COMMAND = [sys.executable, '-m', 'tmreader.cli']

# a real backup of a virtual machine, too large to be committed
REAL = Path(__file__).parents[1] / 'fixtures-local/TM.sparsebundle'
needs_real_backup = pytest.mark.skipif(not REAL.exists(), reason='fixtures-local/TM.sparsebundle is absent')


def run(*args, password=None, prefix=()):
    """Run the tool, with a password on stdin if there is one."""
    stdin = [] if password is None else ['--password-stdin']
    return subprocess.run([*prefix, *COMMAND, *args, *stdin], input=f'{password or ""}\n', capture_output=True, text=True)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def assert_not_started(result, reason):
    """It ended with one line that tells why."""
    assert (result.returncode, result.stdout) == (2, '')
    line, = result.stderr.splitlines()
    assert line.startswith('tm-reader: ') and reason in line


@pytest.fixture
def dest(tmp_path):
    path = tmp_path / 'dest'
    path.mkdir()
    return path


@pytest.mark.parametrize('name', ['hfs-aes128', 'hfs-aes256'])
def test_extracts_an_hfs_backup(dest, name):
    result = run(FIXTURES / f'{name}.sparsebundle', dest, password=PASSWORD)
    assert (result.returncode, result.stderr) == (0, '')
    assert '4 verified, 0 failed, 0 unverified' in result.stdout
    expected = EXPECTED[f'{name}.sparsebundle']
    for copy, original in {
        'latest/HD/dir/inside.txt': '2026-02-01-000000/HD/dir/inside.txt',
        'latest/HD/dir/bigrsrc': '2026-02-01-000000/HD/dir/bigrsrc',
        'deleted/HD/gone.txt': '2026-01-01-000000/HD/gone.txt',
    }.items():
        assert digest(dest / 'Host' / copy) == expected[f'Backups.backupdb/Host/{original}']


@needs_real_backup
def test_extracts_an_apfs_backup(dest):
    # leaves little more than the synthetic files
    exclude = ['--exclude', '[!U]*', '--exclude', 'Users/*/Library*', '--exclude', 'Users/*/.*']
    result = run(REAL, dest, *exclude)
    assert (result.returncode, result.stderr) == (0, '')
    # what was written there in the virtual machine
    for path, content in {
        'latest/Data/Users/*/Documents/synthetic/plain/small.txt': b'hello compressed world\n' * 40,
        # had another content in the older snapshot
        'latest/Data/Users/*/Documents/synthetic/plain/linked_a': b'changed',
        'deleted/Data/Users/*/Documents/synthetic/gone.txt': b'removed-later\n',
    }.items():
        copy, = dest.glob(f'*/{path}')
        assert copy.read_bytes() == content
    big, = dest.glob('*/latest/Data/Users/*/Documents/synthetic/plain/big.txt')
    assert digest(big) == '2d0cad3944c0b4bc381588bea61bc178a2c833757e8b467c11a9a298ef17ee82'


def test_rerun_that_skips_everything_succeeds(dest):
    assert run(HFS, dest, password=PASSWORD).returncode == 0
    result = run(HFS, dest, password=PASSWORD)
    assert (result.returncode, result.stderr) == (0, '')
    assert '0 verified, 0 failed, 0 unverified' in result.stdout


def test_wrong_password_is_reported(dest):
    assert_not_started(run(HFS, dest, password='wrong'), 'password')
    assert list(dest.iterdir()) == []


def test_password_that_is_not_utf_8_is_only_wrong(dest):
    result = subprocess.run([*COMMAND, HFS, dest, '--password-stdin'], input=b'\xff\n', capture_output=True)
    assert result.returncode == 2
    assert b'the password does not unlock' in result.stderr


def test_missing_password_is_reported_without_a_terminal(dest):
    assert_not_started(run(HFS, dest), '--password-stdin')


def test_path_without_a_bundle_is_reported(tmp_path, dest):
    (tmp_path / 'folder').mkdir()
    assert_not_started(run(tmp_path / 'folder', dest), 'is not a sparsebundle')
    assert list(dest.iterdir()) == []


def test_bundle_without_backups_is_reported_without_asking_for_a_password(dest):
    assert_not_started(run(FIXTURES / 'apfs-encrypted-volume.sparsebundle', dest), 'no Time Machine snapshots')
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize('index, reason', [
    ('{"snapshots": ["Host/1"]}\n', 'choose a new one'),
    ('damaged\n', 'line 1 is damaged'),
])
def test_unusable_index_is_reported(dest, index, reason):
    (dest / 'index.jsonl').write_text(index)
    assert_not_started(run(HFS, dest, password=PASSWORD), reason)


def test_destination_inside_the_bundle_is_refused(tmp_path):
    bundle = shutil.copytree(HFS, tmp_path / 'backup.sparsebundle')
    before = sorted(bundle.rglob('*'))
    assert run(bundle, bundle / 'out', password=PASSWORD).returncode == 2
    assert sorted(bundle.rglob('*')) == before


def test_failed_mount_is_one_error(dest):
    result = run(HFS, dest, password=PASSWORD, prefix=['setpriv', '--bounding-set=-sys_admin'])
    assert (result.returncode, result.stdout) == (2, '')
    # libfuse prints the cause itself
    cause, line = result.stderr.splitlines()
    assert cause.startswith('fusermount: ')
    assert line.startswith('tm-reader: could not mount')


def run_on_terminal(*args, password):
    """Run the tool, type the password when asked, and return the exit code and what was printed since."""
    process, terminal = pty.fork()
    if not process:
        os.execv(sys.executable, [*COMMAND, *args])
    prompt = output = b''
    while b'Password: ' not in prompt:
        prompt += os.read(terminal, 1024)
    os.write(terminal, password + b'\n')
    try:
        while data := os.read(terminal, 1024):
            output += data
    except OSError:
        # how Linux reports that the other side is closed
        pass
    os.close(terminal)
    return os.waitstatus_to_exitcode(os.waitpid(process, 0)[1]), output.decode().strip()


def test_password_is_asked_for_on_a_terminal(dest):
    code, output = run_on_terminal(HFS, dest, password=PASSWORD.encode())
    assert code == 0
    assert PASSWORD not in output


def test_typed_password_that_is_not_utf_8_is_one_error(dest):
    code, output = run_on_terminal(HFS, dest, password=b'secret\xff')
    assert code == 2
    line, = output.splitlines()
    # without the cause, which would show a part of the password
    assert line.startswith('tm-reader: ') and 'not valid UTF-8' in line and '0xff' not in line


def test_path_that_cannot_be_resolved_is_reported(tmp_path, dest):
    loop = tmp_path / 'loop'
    loop.symlink_to(loop)
    assert_not_started(run(loop, dest), 'loop')


def test_failed_entry_is_listed_and_fails_the_run(dest):
    (dest / 'Host/latest/HD/dir/inside.txt').mkdir(parents=True)
    result = run(HFS, dest, password=PASSWORD)
    assert result.returncode == 1
    line, = result.stderr.splitlines()
    assert line.startswith('failed: Host/2026-02-01-000000/HD/dir/inside.txt: ')
    assert '3 verified, 1 failed, 0 unverified' in result.stdout


def test_unverified_entry_fails_the_run_and_stays_on_one_line(dest, monkeypatch, capsys):
    class Snapshot:
        machine, date = 'Host', '1'

    def extract(*_):
        # the source of a result is gone when it arrives
        yield Entry('latest', 'HD', 'a\nb\x1b', None, Snapshot), Result('unverified', reason='unknown')

    # no fixture has a type of compression that is not known
    monkeypatch.setattr(cli, 'extract', extract)
    assert cli.main([str(HFS), str(dest)]) == 1
    assert capsys.readouterr().err == 'unverified: Host/1/HD/a\\nb\\x1b: unknown\n'


def test_backup_that_changes_fails_the_run(tmp_path, dest, monkeypatch, capsys):
    bundle = shutil.copytree(HFS, tmp_path / 'backup.sparsebundle')

    def walk_and_change(snapshots, exclude):
        yield from walk(snapshots, exclude)
        (bundle / 'bands/fff').touch()

    # nothing else changes the backup at a moment within the run
    monkeypatch.setattr(extract_module, 'walk', walk_and_change)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(f'{PASSWORD}\n'))
    assert cli.main([str(bundle), str(dest), '--password-stdin']) == 1
    output = capsys.readouterr()
    assert output.out == ''
    line, = output.err.splitlines()
    assert 'backup changed while reading' in line


@pytest.mark.parametrize('number', [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize('mounts', [1, 2])
def test_stopped_run_leaves_no_mount(dest, number, mounts):
    before = Path('/proc/mounts').read_text()
    process = subprocess.Popen(
        [*COMMAND, HFS, dest, '--password-stdin'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    process.stdin.write(f'{PASSWORD}\n')
    process.stdin.flush()
    while len(Path('/proc/mounts').read_text().splitlines()) < len(before.splitlines()) + mounts:
        assert process.poll() is None
        time.sleep(0.001)
    # Ctrl-C reaches all processes of a terminal
    os.killpg(process.pid, number)
    output, errors = process.communicate(timeout=20)
    assert process.returncode == 130
    assert Path('/proc/mounts').read_text() == before
    assert output == ''
    line, = errors.splitlines()
    assert 'interrupted' in line
