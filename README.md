# time-machine-reader

Extracts files from a Time Machine `.sparsebundle` on a NAS or another Linux machine, without a Mac. It reads HFS+ and
APFS backups, encrypted or not, checks every copy against the backup, and never writes to the backup.

## Status

Tested in a Linux container (arm64) and on a Synology NAS (x86_64, DSM kernel 4.4), with generated images and one real
APFS backup of a virtual machine.

**Not tested:** HFS+ backups made by Time Machine itself.

This is early software: no extraction of a large real backup has run to the end yet.

## Run

Build the image once:

    docker build --tag tm-reader .

Then, with no backup running to that bundle:

    docker run --rm -it --init --network none \
        --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor=unconfined \
        --volume /path/to/Mac.sparsebundle:/backup:ro \
        --volume /path/to/destination:/out \
        tm-reader /backup /out

FUSE needs the device, the capability and the AppArmor option. The container has no network.

**Memory:** about 2 GB per million files in the backup. This was measured with tracemalloc, not at real
scale.

**Space:** the destination needs room for a full copy of every hard-linked file and for sparse files in full.

**The destination must be outside the bundle.** The tool refuses one inside it, but cannot notice that in Docker, where
the two are separate mounts.

    tm-reader BUNDLE DEST [--exclude PATTERN]... [--password-stdin]

- It asks for the password if the backup needs one. `--password-stdin` reads it from the first line of stdin instead;
  use `docker run -i` without `-t` for that.
- `--exclude` skips the paths that match, and all below them. Patterns apply to the whole path in a volume, such as
  `Users/*/Library`; `*` also matches `/`. They are **case-sensitive**, also for volumes that are not.

There is no progress output for the first minute, or while it skips what an earlier run verified.

| Exit code | Meaning |
| --- | --- |
| 0 | everything is verified |
| 1 | something is `failed` or `unverified`, or the backup changed during the run |
| 2 | it could not start, or an error stopped it |
| 130 | interrupted, by Ctrl-C or SIGTERM |

## Output

    DEST/index.jsonl
    DEST/<machine>/latest/<volume>/...
    DEST/<machine>/deleted/<volume>/...

- `latest` is what the newest complete backup of each volume holds. **The old name of a renamed volume counts as a
  volume of its own**, so its last state is in `latest` too.
- `deleted` is what only older backups hold, each path in its newest version.
- What is at or below a path that the newest backup cannot list is taken from older ones, into `latest`. But **a file
  whose content is unreadable in the newest backup is not replaced by an older copy**: it is listed as failed.
- Names that are too long, or that differ only in case or Unicode normalization, get a hash suffix. So do names that
  clash with a `._name` file, such as when the backup holds a real file `._x` next to `x`.
- `index.jsonl` starts with the list of backups. Then it has a line for each entry, with its original and new path,
  SHA-256 and status. If there are several for the same entry, the last one counts.

### Preserved

Content, modification times, permissions, symlinks, resource forks, Finder info and other extended attributes. The last
three go into AppleDouble files (`._name`) next to the copy, which macOS understands.

**Not preserved: ownership and ACLs**, setuid and setgid bits, hard links (each name gets its own copy), sparse files
(holes are written as zeros), the compression of compressed files, `com.apple.provenance`, and on HFS+ the attributes of
symlinks.

**The copies belong to root but keep their original permissions**, so other users, also over SMB, may not be able to read
them. Change the owner afterwards if needed.

## What "verified" means

The backup was read twice, both reads agree, and the copy, read back from the destination, matches them. The system can
answer these reads from its cache in memory, so they do not prove what is on the disks.

- Compressed files are also checked by a second decoder. On APFS that one works on the stored data as the first program
  reads it, and for zlib both use the same library.
- **Uncompressed data and APFS resource forks have no second reader.** If the program that reads the file system got them
  wrong the same way twice, that would not be noticed. HFS+ resource forks are also read by libfshfs.
- `unverified` means that no second decoder knows the type of compression. The copy matches what was read.
- `failed` means that the entry could not be read, copied or confirmed. Do not rely on a copy of it.

## Running it again

The same command continues an interrupted run, and tries again what failed. It skips what is verified, if the copy still
has the same kind and size, and its `._name` file is still there.

- **Damage to a copy that keeps its size is not detected** by that. Compare with the SHA-256 in the index if in doubt.
- Nothing is flushed to disk explicitly (**no fsync**). After a power loss, the index can list copies that did not fully
  reach the disk.
- Each start removes the temporary `.tm-reader-*` folders that a killed run left in the destination.
- A run that is stopped just while it mounts something may leave that mount behind. In Docker it is gone once the
  container exits.
- An entry whose path is taken by the verified copy of another one stays `failed` in every run. Choose a new destination
  to get it.
- A destination belongs to one list of backups. Once Time Machine added or removed one, choose a new destination.
- If the backup changes during a run, the run stops, and what it read since the last check (at most every minute) counts
  as failed.

## How it works

The tool decrypts the bundle and serves the partition in it as a read-only file through FUSE.
[hfsfuse](https://github.com/0x09/hfsfuse) or [apfs-fuse](https://github.com/sgan81/apfs-fuse) mounts that, both built
from pinned commits, apfs-fuse with the fix in `patches/`. libfshfs and libfmos are the second readers.

## Tests

`./test.sh` builds the image and runs the tests in it. Arguments go to pytest.

**The tests that extract an APFS backup need a real one** in `fixtures-local/TM.sparsebundle`, which is not in the
repository. Without it they are skipped, and `./test.sh` does not cover the extraction of APFS backups.

## License

MIT, see [LICENSE](LICENSE), except for `patches/apfs-fuse-xattr-slices.patch`: it changes apfs-fuse, and is under the
license of that, GPL-2.0-or-later.

The Docker image also contains hfsfuse, apfs-fuse and libraries, which have their own licenses.
