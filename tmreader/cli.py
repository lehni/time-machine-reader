"""The command line: extract a backup, and tell what could not be verified."""

import argparse
import signal
import sys
from collections import Counter
from contextlib import closing
from getpass import getpass
from pathlib import Path

from tmreader.extract import BackupChanged, extract
from tmreader.index import DestinationInUse, IndexDamaged, SnapshotsChanged
from tmreader.partition import NoPartition
from tmreader.readers import NotTimeMachine
from tmreader.unlock import NotABundle, WrongPassword

# what a user can do something about; the last two are the errors of the system and of the FUSE programs
ERRORS = (
    NotABundle, WrongPassword, NoPartition, NotTimeMachine, SnapshotsChanged, IndexDamaged, DestinationInUse,
    OSError, RuntimeError,
)
PROGRESS_STEP = 1000


def main(argv: list[str] | None = None) -> int:
    """Return 0 if all is verified, 1 if not, 2 after an error, and 130 if interrupted."""
    args = _parse(argv)
    # otherwise it would end the program without unmounting
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        if args.dest.resolve().is_relative_to(args.bundle.resolve()):
            _print_error('tm-reader: DEST is inside BUNDLE, which must not be written to')
            return 2
        if args.password_stdin:
            return _run(args, sys.stdin.readline().rstrip('\r\n'))
        try:
            return _run(args, None)
        except WrongPassword as error:
            if not sys.stdin.isatty():
                raise WrongPassword('the backup needs a password, use a terminal or --password-stdin') from error
        return _run(args, _ask_password())
    except (KeyboardInterrupt, EOFError):
        _print_error('tm-reader: interrupted, the same command continues')
        return 130
    except BackupChanged as error:
        _print_error(f'tm-reader: {error}, nothing read since the last check counts as verified')
        return 1
    except ERRORS as error:
        _print_error(f'tm-reader: {error}')
        return 2


def _parse(argv):
    parser = argparse.ArgumentParser(
        prog='tm-reader', description='Extract verified files from a Time Machine sparsebundle.'
    )
    parser.add_argument('bundle', metavar='BUNDLE', type=Path, help='the sparsebundle, which is only read')
    parser.add_argument('dest', metavar='DEST', type=Path, help='the folder to extract to')
    parser.add_argument(
        '--exclude', metavar='PATTERN', action='append', default=[],
        help='skip the paths in a volume that match, such as "Users/*/Library"; can be repeated',
    )
    parser.add_argument('--password-stdin', action='store_true', help='read the password from the first line of stdin')
    return parser.parse_args(argv)


def _ask_password():
    try:
        return getpass()
    except UnicodeDecodeError:
        # its message would show a part of the password
        raise WrongPassword('the typed password is not valid UTF-8, use --password-stdin for it') from None


def _run(args, password):
    totals = Counter()
    with closing(extract(args.bundle, args.dest, password, args.exclude)) as results:
        for entry, result in results:
            totals[result.status] += 1
            if result.status != 'verified':
                snapshot = entry.snapshot
                original = f'{snapshot.machine}/{snapshot.date}/{entry.volume}/{entry.relpath}'
                _print_error(f'{result.status}: {original}: {result.reason}')
            if totals.total() % PROGRESS_STEP == 0:
                print(f'{totals.total()} entries so far', flush=True)
    # only here, as results arrive in batches: a run that stops earlier did more than it could count
    counts = ', '.join(f'{totals[status]} {status}' for status in ('verified', 'failed', 'unverified'))
    print(f'{counts} (without what an earlier run verified)')
    return 0 if totals['verified'] == totals.total() else 1


def _print_error(line):
    # names can hold line breaks, control characters and invalid UTF-8
    print(''.join(char if char.isprintable() else ascii(char)[1:-1] for char in line), file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
