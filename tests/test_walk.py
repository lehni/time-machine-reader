import errno
import os
import subprocess
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import pytest

from tmreader.readers import Snapshot, read_apfs_fork
from tmreader.walk import walk


def snapshot(tmp_path, date, files, machine='Host', case_sensitive=False):
    """Lay out `{volume/relpath: content}` in a folder that stands for a snapshot."""
    folder = tmp_path / machine / date
    folder.mkdir(parents=True)
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    volumes = {volume.name: volume for volume in sorted(folder.iterdir())}
    return Snapshot('hfs', machine, date, volumes, case_sensitive, '', read_apfs_fork)


def found(snapshots, exclude=()):
    return [(entry.section, entry.volume, entry.relpath, entry.snapshot.date) for entry in walk(snapshots, list(exclude))]


def relpaths(snapshots, exclude=()):
    return [relpath for _, _, relpath, _ in found(snapshots, exclude)]


@contextmanager
def bound(folder, target):
    """Show a folder at another path too, like a directory hard link."""
    subprocess.run(['mount', '--bind', folder, target], check=True)
    try:
        yield
    finally:
        subprocess.run(['umount', target], check=True)


def test_everything_in_the_newest_snapshot_is_latest_with_folders_first(tmp_path):
    new = snapshot(tmp_path, '2', {'HD/dir/sub/file': 'x'})
    assert found([new]) == [
        ('latest', 'HD', 'dir', '2'),
        ('latest', 'HD', 'dir/sub', '2'),
        ('latest', 'HD', 'dir/sub/file', '2'),
    ]


def test_deleted_file_appears_once_with_its_newest_content(tmp_path):
    snapshots = [
        snapshot(tmp_path, '3', {'HD/kept': 'new'}),
        snapshot(tmp_path, '2', {'HD/kept': 'old', 'HD/gone': 'second'}),
        snapshot(tmp_path, '1', {'HD/gone': 'first'}),
    ]
    entries = [(e.section, e.relpath, e.source.read_text()) for e in walk(snapshots, [])]
    assert entries == [('latest', 'kept', 'new'), ('deleted', 'gone', 'second')]


def test_volume_missing_from_the_newest_snapshot_is_latest_from_its_own_newest(tmp_path):
    snapshots = [
        snapshot(tmp_path, '3', {'HD/a': ''}),
        snapshot(tmp_path, '2', {'HD/a': '', 'Disk/b': ''}),
        snapshot(tmp_path, '1', {'HD/a': '', 'Disk/b': '', 'Disk/c': ''}),
    ]
    assert found(snapshots) == [
        ('latest', 'HD', 'a', '3'),
        ('latest', 'Disk', 'b', '2'),
        ('deleted', 'Disk', 'c', '1'),
    ]


def test_machines_are_kept_apart(tmp_path):
    snapshots = [
        snapshot(tmp_path, '2', {'HD/a': ''}, machine='One'),
        snapshot(tmp_path, '1', {'HD/a': ''}, machine='Two'),
    ]
    assert found(snapshots) == [('latest', 'HD', 'a', '2'), ('latest', 'HD', 'a', '1')]


@pytest.mark.parametrize('case_sensitive, deleted', [(False, []), (True, [('deleted', 'HD', 'name', '1')])])
def test_case_only_rename_is_deleted_only_on_a_case_sensitive_volume(tmp_path, case_sensitive, deleted):
    snapshots = [
        snapshot(tmp_path, '2', {'HD/Name': ''}, case_sensitive=case_sensitive),
        snapshot(tmp_path, '1', {'HD/name': ''}, case_sensitive=case_sensitive),
    ]
    assert found(snapshots) == [('latest', 'HD', 'Name', '2'), *deleted]


def test_change_of_unicode_form_is_not_a_deletion(tmp_path):
    composed = 'Zürich'
    decomposed = unicodedata.normalize('NFD', composed)
    snapshots = [snapshot(tmp_path, '2', {f'HD/{composed}': ''}), snapshot(tmp_path, '1', {f'HD/{decomposed}': ''})]
    assert relpaths(snapshots) == [composed]


def test_names_that_compare_equal_within_one_snapshot_are_all_kept(tmp_path):
    # HFS+ keeps some names apart that compare equal here
    new = snapshot(tmp_path, '2', {'HD/K': '', 'HD/\N{KELVIN SIGN}': ''})
    assert relpaths([new]) == ['K', '\N{KELVIN SIGN}']


@pytest.mark.parametrize('old, new', [('file', 'folder'), ('folder', 'file'), ('file', 'symlink'), ('symlink', 'file')])
def test_path_that_changed_its_kind_is_also_deleted(tmp_path, old, new):
    newest, older = (snapshot(tmp_path, date, {'HD/other': ''}) for date in ('2', '1'))
    make = {'file': lambda path: path.write_text(''), 'folder': Path.mkdir, 'symlink': lambda path: path.symlink_to('other')}
    make[new](newest.volumes['HD'] / 'name')
    make[old](older.volumes['HD'] / 'name')
    assert found([newest, older]) == [
        ('latest', 'HD', 'name', '2'),
        ('latest', 'HD', 'other', '2'),
        ('deleted', 'HD', 'name', '1'),
    ]


def test_path_that_cannot_be_read_in_the_newest_snapshot_is_latest_from_an_older_one(tmp_path):
    # the longer root of the newest snapshot makes the same path too long there only
    newest_date = '2' * 200
    newest, older = (snapshot(tmp_path, date, {'HD/x': ''}) for date in (newest_date, '1'))
    # the folder of the file ends 55 bytes short of the limit of 4095 in the newest snapshot
    count, rest = divmod(4040 - len(str(newest.volumes['HD'])) - 1, 100)
    relpath = '/'.join(['n' * 99] * count + ['m' * (rest or 1), 'f' * 99])
    for each in (newest, older):
        folder = os.open(each.volumes['HD'], os.O_RDONLY)
        *folders, name = relpath.split('/')
        for part in folders:
            os.mkdir(part, dir_fd=folder)
            child = os.open(part, os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = child
        os.close(os.open(name, os.O_CREAT, dir_fd=folder))
        os.close(folder)
    entries = [(e.section, e.snapshot.date, e.error and e.error.errno) for e in walk([newest, older], []) if e.relpath == relpath]
    assert entries == [('latest', newest_date, errno.ENAMETOOLONG), ('latest', '1', None)]


def test_what_is_in_a_folder_that_cannot_be_read_in_the_newest_snapshot_is_latest(tmp_path):
    newest = snapshot(tmp_path, '2', {'HD/dir/file': ''})
    older = snapshot(tmp_path, '1', {'HD/dir/loop/old': '', 'HD/gone': ''})
    loop = newest.volumes['HD'] / 'dir/loop'
    loop.mkdir()
    with bound(newest.volumes['HD'] / 'dir', loop):
        entries = found([newest, older])
    assert entries[-2:] == [('latest', 'HD', 'dir/loop/old', '1'), ('deleted', 'HD', 'gone', '1')]


def test_everything_on_a_volume_that_cannot_be_read_in_the_newest_snapshot_is_latest(tmp_path):
    newest, older = snapshot(tmp_path, '2', {'HD/a': ''}), snapshot(tmp_path, '1', {'HD/dir/b': ''})
    newest.volumes['HD'] = tmp_path / 'absent'
    assert found([newest, older]) == [
        ('latest', 'HD', '', '2'),
        ('latest', 'HD', 'dir', '1'),
        ('latest', 'HD', 'dir/b', '1'),
    ]


def test_symlinks_are_entries_and_never_followed(tmp_path):
    new = snapshot(tmp_path, '2', {'HD/dir/file': ''})
    (new.volumes['HD'] / 'link').symlink_to('dir')
    (new.volumes['HD'] / 'dangling').symlink_to('absent')
    assert relpaths([new]) == ['dangling', 'dir', 'dir/file', 'link']


def test_exclude_skips_matching_paths_and_what_is_in_them(tmp_path):
    files = {'HD/Library/Caches/a': '', 'HD/Library/b': '', 'HD/dir/c.tmp': ''}
    snapshots = [snapshot(tmp_path, '2', files), snapshot(tmp_path, '1', {**files, 'HD/Library/Caches/old': ''})]
    assert relpaths(snapshots, ['Library/Caches', '*.tmp']) == ['Library', 'Library/b', 'dir']


def test_exclude_pattern_with_a_trailing_slash_matches_the_folder(tmp_path):
    new = snapshot(tmp_path, '2', {'HD/dir/file': '', 'HD/kept': ''})
    assert relpaths([new], ['dir/']) == ['kept']


def test_exclude_matches_names_in_either_unicode_form(tmp_path):
    new = snapshot(tmp_path, '2', {f'HD/{unicodedata.normalize("NFD", "Zürich")}': ''})
    assert relpaths([new], ['Zürich']) == []


def test_folder_that_cannot_be_read_is_an_entry_with_the_error_in_every_snapshot(tmp_path):
    name = 'n' * 250
    snapshots = [snapshot(tmp_path, date, {'HD/file': ''}) for date in ('2', '1')]
    for each in snapshots:
        # deeper than a path may be long, so the last folders cannot be read
        folder = os.open(each.volumes['HD'], os.O_RDONLY)
        for _ in range(17):
            os.mkdir(name, dir_fd=folder)
            child = os.open(name, os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = child
        os.close(folder)
    failed = [(e.section, e.snapshot.date, e.error.errno) for e in walk(snapshots, []) if e.error]
    assert failed == [('latest', '2', errno.ENAMETOOLONG), ('latest', '1', errno.ENAMETOOLONG)]


def test_folder_that_contains_itself_is_reported_instead_of_entered(tmp_path):
    new = snapshot(tmp_path, '2', {'HD/dir/file': ''})
    loop = new.volumes['HD'] / 'dir/loop'
    loop.mkdir()
    # like a directory hard link to a parent
    with bound(new.volumes['HD'] / 'dir', loop):
        entries = [(e.relpath, e.error and e.error.errno) for e in walk([new], [])]
    assert entries == [('dir', None), ('dir/file', None), ('dir/loop', errno.ELOOP)]
