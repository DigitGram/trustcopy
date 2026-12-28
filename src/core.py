# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""The TrustCopy copy engine without GTK: verification, conflict handling, pause and clean cancel, so it can be
tested headless. Settings and the Files (Nautilus) integration live in desktop.py."""
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
import threading
import time
import unicodedata
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

try:
    from gi.repository import GLib  # only for a readable size in one message: the engine runs without PyGObject
except ImportError:
    GLib = None

from i18n import _

__version__ = "1.9"
AUTHOR = "DigitGram"
COPYRIGHT = "© 2026 DigitGram"
# What's New in the About dialog: the notes of this version (AppStream markup: <p>, <ul>/<ol> with <li>, <em>, <code>), in English.
# A version without an entry shows no such page, so a release that forgets it shows nothing stale.
RELEASE_NOTES = {
    "1.9": "<p>TrustCopy now opens with a start window: drop, choose or paste files, then pick a drive, a recently used folder or any other folder. "
           "The settings have moved to the main menu.</p>",
    "1.8": "<p>The file list can be searched, and Ctrl+W closes windows. The time left is more accurate when there are many small files.</p>"
           "<p>In scripts, <code>trustcopy copy</code> and <code>trustcopy move</code> with <code>--to</code> now print text and return an exit code "
           "instead of opening a window. Ctrl+C cancels reliably, even while TrustCopy is asking about a file.</p>",
    "1.7": "<p>A file that another program puts in the target folder during a copy is no longer replaced: it stays, and the copy is saved "
           "as “name (2)”. The file list shows the new name.</p>"
           "<p>Files with very long names can be copied, and Cancel and Pause also work while TrustCopy is still counting files.</p>",
    "1.6": "<p>“Overwrite if newer” no longer copies every file again on USB sticks and SD cards. FAT stores file times "
           "in 2-second steps, so times less than 2 seconds apart now count as the same, as the conflict dialog already showed them. "
           "A file whose size changed is still replaced.</p>"
           "<p>The About window links to the website, bug reports and discussions, and has a Troubleshooting page "
           "with details you can paste into a bug report.</p>",
    "1.5.1": "<p>Copying to a phone mounted through GSConnect (or any other target that does not report its free space) "
             "no longer stops with “Not enough space”.</p>",
}

CHUNK = 1 << 20  # small enough for a smooth progress bar even on slow network shares
SYNC_MIN, SYNC_MAX = 1 << 20, 32 << 20  # flush after this much: about 0.2 s of data, within these limits. The page cache swallows the first gigabytes, the graph and the ETA would show RAM speed
RETRIES = 3
# What opening, flushing and renaming one file costs, as the bytes a drive moves in that time: measured on an NVMe SSD, and about right for sticks and hard disks,
# which are slower at both. shortcut: too much for a slow network share, where the time left starts too high; measure the cost during the job if that bites.
FILE_COST = 512 << 10
PART = ".trustpart"  # the ending of every temp file, see _temp_path
FICLONE = 0x40049409
SPARSE_MIN = 1 << 20  # a file is looked at for holes from this size, and when at least this much of it is one
FALLOC_FL_KEEP_SIZE = 1  # claim the clusters only: mode 0 makes FAT write the whole file full of zeros first
FULL = {errno.ENOSPC, errno.EDQUOT}  # the disk or the user's quota: every following file would fail too
UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, errno.ENOSYS}  # what a file system answers that cannot flush, or rename without replacing
NO_KERNEL_COPY = {errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}

try:  # the raw call, not os.posix_fallocate: glibc emulates it by writing every block when the filesystem has none (SMB, FUSE)
    _fallocate = ctypes.CDLL(None, use_errno=True).fallocate64
    _fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
except (OSError, AttributeError):
    _fallocate = None
try:  # Python has no rename that refuses to replace
    _renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    _renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
except (OSError, AttributeError):
    _renameat2 = None
AT_FDCWD, RENAME_NOREPLACE = -100, 1


def rename(src, dst, replace):
    """os.replace, or without `replace` a rename that raises FileExistsError when `dst` exists, checked by the kernel in the same step.
    shortcut: a filesystem that cannot do that (NFS, some FUSE mounts) gets a look right before the rename; a file born in between is lost."""
    if replace:
        return os.replace(src, dst)
    if _renameat2:
        if _renameat2(AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), RENAME_NOREPLACE) == 0:
            return
        if (code := ctypes.get_errno()) not in UNSUPPORTED:
            raise OSError(code, os.strerror(code), src, None, dst)
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
    os.rename(src, dst)


def _temp_path(path):
    """A new name beside `path` for the file while it is written, such as "film.mkv.1f3a9c0d.trustpart": random, so jobs never share one and
    nobody else's file is in the way, and with the start of the real name (100 bytes, so it always fits), which tells what a leftover was."""
    folder, name = os.path.split(path)
    start = os.fsencode(name)[:100].decode("utf-8", "ignore")  # "ignore": the cut may go through a letter
    return os.path.join(folder, f"{start}.{secrets.token_hex(4)}{PART}")


def _problem(e, dst):
    """The text for an OSError about `dst`. FAT and exFAT only say "Invalid argument" to a name they do not allow, which helps nobody."""
    bad = sorted({c for c in os.path.basename(dst) if c < " " or c in '"*:<>?\\|'}) if e.errno == errno.EINVAL else ()
    if bad:
        return _("The target file system does not allow these characters in names: {chars}").format(chars=" ".join("“%s”" % (c if c.isprintable() else "\\x%02x" % ord(c)) for c in bad))
    return e.strerror or str(e)


def _reserve(fd, size, offset=0):
    """Claim the room for a file before writing it: a full target stops a 40 GB file at once, not after 40 GB.
    True if reserved. Only a full target and a file too big for the filesystem (over 4 GiB on FAT32, which would fail after 4 GiB,
    three times) are errors: where the filesystem cannot reserve (exFAT and many network shares refuse KEEP_SIZE), copying goes on as before.
    shortcut: a compressing filesystem (btrfs) reserves the uncompressed size, so a nearly full one may refuse a file that would have fit."""
    if not (size and _fallocate):
        return False
    if _fallocate(fd, FALLOC_FL_KEEP_SIZE, offset, size) == 0:
        return True
    if (code := ctypes.get_errno()) in FULL | {errno.EFBIG}:
        raise OSError(code, os.strerror(code))
    return False


def _data_extents(fd):
    """[(offset, length)] of the parts of an open file that hold data, and its size, when it has holes of 1 MiB or more (a sparse file: a VM disk,
    a preallocated download); None for an ordinary file and wherever the filesystem cannot say (SEEK_DATA/SEEK_HOLE)."""
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) and st.st_size >= SPARSE_MIN and st.st_blocks * 512 + SPARSE_MIN <= st.st_size):
            return None  # what the filesystem has allocated is the file, or all but a little of it
        found, pos = [], 0
        while pos < st.st_size:
            try:
                start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError as e:
                if e.errno == errno.ENXIO:  # no data after pos: the rest is a hole
                    break
                raise
            end = os.lseek(fd, start, os.SEEK_HOLE)
            found.append((start, end - start))
            pos = end
        os.lseek(fd, 0, os.SEEK_SET)
        return found, st.st_size
    except (OSError, AttributeError):
        return None


def _room(src, size):
    """The room a copy of the file takes on the target: its size, or for a sparse file (holes of 1 MiB or more, which stay holes) what it has allocated."""
    try:
        return _needs(os.lstat(src), size)
    except OSError:
        return size


def _needs(info, size):
    allocated = info.st_blocks * 512
    return allocated if size >= SPARSE_MIN and allocated + SPARSE_MIN <= size else size


def _sync_dir(path):
    """Put a folder's entries on the disk: a rename lives in the cache until then, and a crash or a pulled stick undoes it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except PermissionError:  # a folder we may write to but not read cannot be flushed alone
        os.sync()
        return
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in UNSUPPORTED:  # some FUSE/SMB mounts cannot flush a folder; there is nothing better to do
            raise
    finally:
        os.close(fd)


def _make_target(path):
    """Creates the folder `path` where it is missing. Returns the folders that got a new entry by it: a move flushes them before a source goes."""
    parents, folder = [], path
    while not os.path.isdir(folder):
        folder = os.path.dirname(folder)
        parents.append(folder)
    os.makedirs(path, exist_ok=True)
    return parents


PROGRAM = os.path.dirname(os.path.abspath(__file__))


def _lock(kind):
    """An flock on the program's folder, which stays the same when an update replaces the files in it. Returns its file descriptor, or None while
    another process holds a conflicting lock. The kernel drops the lock with the process, so a crash leaves none behind."""
    fd = os.open(PROGRAM, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, kind | fcntl.LOCK_NB)
        return fd
    except OSError as e:
        os.close(fd)
        if isinstance(e, BlockingIOError):
            return None
        raise


def _job_lock():
    """The lock every running job shares, so job_running() sees it from any process; the job closes it. None where locks do not work
    (some network homes): the job runs all the same."""
    with contextlib.suppress(OSError):
        for _attempt in range(20):  # job_running() of another process holds it for a moment
            if (fd := _lock(fcntl.LOCK_SH)) is not None:
                return fd
            time.sleep(0.01)
    return None


def job_running():
    """True while a job runs in any TrustCopy of this installation: its temp files look just like leftovers."""
    with contextlib.suppress(OSError):
        if (fd := _lock(fcntl.LOCK_EX)) is None:
            return True
        os.close(fd)
    return False


TIME_FUZZ_NS = 2_000_000_000  # FAT stores file times in 2-second steps: a copy of a copy there is not older
PRECISE_TIMES = {"ext4", "btrfs", "xfs", "zfs", "f2fs", "bcachefs", "tmpfs"}  # file times to the nanosecond: the tolerance applies, but needs no hint


def fs_type(path, mountinfo="/proc/self/mountinfo"):
    """The type of the filesystem `path` (absolute, symlinks resolved) lies on ("ext4", "vfat", "fuse.sshfs" ...), from the kernel's mount table, or None."""
    try:
        found, kind = -1, None
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as table:
            for line in table:
                fields = line.split()
                mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])  # a space is \040 there
                inside = path == mount or path.startswith(mount.rstrip("/") + "/")
                if inside and len(mount) >= found:  # the deepest mount wins; of two on one place the later, which hides the first
                    found, kind = len(mount), fields[fields.index("-", 6) + 1]
        return kind
    except (OSError, ValueError, IndexError):
        return None


def precise_times(*paths):
    """True when every path lies on a filesystem that keeps file times exactly, so the 2 seconds of TIME_FUZZ_NS make no difference
    there. Unknown filesystems count as imprecise: a hint about the tolerance is better shown once too often than missing on a stick."""
    # the folder resolved, the name not: a file that is a symlink is compared and replaced itself, so its own filesystem counts
    return all(fs_type(os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(path))), os.path.basename(path))) in PRECISE_TIMES
               for path in paths)


def compare(src, dst):
    """How the new file compares with the existing one, for the conflict question: (text, kind) with kind "same" (a hint that it is the very file, never
    a proof), "good" (only things in favour of the new one) or "bad" (something speaks against it). Cheap: size and modification time, no reading."""
    new, old = os.lstat(src), os.lstat(dst)
    parts = []  # (word, is it in favour of the new file)
    if abs(new.st_mtime_ns - old.st_mtime_ns) >= TIME_FUZZ_NS:
        parts.append((_("Newer"), True) if new.st_mtime_ns > old.st_mtime_ns else (_("Older"), False))
    if new.st_size != old.st_size:
        parts.append((_("Larger"), True) if new.st_size > old.st_size else (_("Smaller"), False))
    if not parts:
        return _("Same size and time"), "same"
    # TRANSLATORS: the separator between two words of the hint on a conflict, as in "Newer, larger"
    text = _(", ").join([parts[0][0]] + [word.lower() for word, _good in parts[1:]])
    return text, "good" if all(good for _word, good in parts) else "bad"


def _stamp(st):
    """What tells a source apart from the one that was read: saving a file changes its times (ctime even when a tool sets mtime back), mostly its size too.
    shortcut: a save of the same size within the time resolution of the source's filesystem (2 s on FAT) is not seen; hash the source again if that bites."""
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


class Cancelled(Exception):
    pass


class _Crc32:
    """hashlib-style wrapper so every checksum is used the same way."""

    def __init__(self):
        self.value = 0

    def update(self, data):
        self.value = zlib.crc32(data, self.value)

    def digest(self):
        return self.value.to_bytes(4, "big")


# crc32: fastest, catches accidental corruption; sha256: cryptographic. (BLAKE2b was offered up to 1.2: with the SHA instructions of a recent CPU SHA-256 is faster, so "medium" was wrong there)
ALGOS = {"crc32": _Crc32, "sha256": hashlib.sha256}


class _Tee:
    """Feeds the bytes of a copy to the checksum that verifies it (`main`, may be None) and to the one for the checksum file (`side`)."""

    def __init__(self, main, side):
        self.main, self.side = main, side

    def update(self, data):
        if self.main:
            self.main.update(data)
        self.side.update(data)


# the checksum file (strongest first, as in HashTally): key -> (hasher, name for several items, ending for one, digest length in hex)
SUM_ALGOS = {
    "sha512": (hashlib.sha512, "SHA512SUMS", ".sha512", 128),
    "sha256": (hashlib.sha256, "SHA256SUMS", ".sha256", 64),
    "sha1": (lambda: hashlib.sha1(usedforsecurity=False), "SHA1SUMS", ".sha1", 40),  # not for security either: old mirrors and tools still publish it
    "md5": (lambda: hashlib.md5(usedforsecurity=False), "MD5SUMS", ".md5", 32),  # not for security: it is the format old mirrors and tools read
    "crc32": (_Crc32, "checksums.sfv", ".sfv", 8),
}


def hash_speeds(seconds=0.2):
    """{algorithm: bytes per second} of every checksum the app offers on this machine, one core, from memory (no disk involved).
    Only a guide: a disk is often slower, and several files hash side by side."""
    makers = {**ALGOS, **{key: item[0] for key, item in SUM_ALGOS.items()}}
    block, speeds = os.urandom(CHUNK), {}
    for key, make in makers.items():
        h = make()
        h.update(block)  # warm up: the first call pays for the set-up
        done, start = 0, time.perf_counter()
        while (spent := time.perf_counter() - start) < seconds:
            h.update(block)
            done += CHUNK
        speeds[key] = done / spent
    return speeds


SECURE = ("sha512", "sha256")  # the checksums that hold against deliberate changes; CRC32 only finds accidents, MD5 and SHA-1 are broken


def speed_advice(speeds):
    """(the fastest secure checksum, the fastest one overall if that is not a secure one else None) from `hash_speeds`."""
    best = max(SECURE, key=speeds.get)
    fastest = max(speeds, key=speeds.get)
    return best, (None if fastest in SECURE else fastest)


def format_sums(algo, entries):
    """The text of a checksum file from {path: hex}: GNU style (`hash  path`, what sha256sum -c reads), or SFV (`path CRC`) for crc32.
    A name with a backslash or a line break is escaped the GNU way."""
    lines = []
    for path, digest in entries.items():
        if algo == "crc32":
            lines.append(f"{path} {digest.upper()}")
        elif "\\" in path or "\n" in path or "\r" in path:  # as coreutils escapes: \r too, or a reader that splits at it would cut the name
            lines.append("\\" + digest + "  " + path.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r"))
        else:
            lines.append(f"{digest}  {path}")
    return "".join(line + "\n" for line in lines)


def refuse_sfv_names(algo, names):
    """Raises OSError for a name an SFV cannot hold: it has no escaping, so a line break cuts the name, ";" or "#" makes it a comment and
    blanks at its end are lost."""
    if algo == "crc32":
        for name in names:
            if "\n" in name or name != name.rstrip() or name.lstrip()[:1] in ("", ";", "#"):
                raise OSError(f"{name}: " + _("An SFV file cannot hold this name. Please choose another algorithm."))


def parse_sums(algo, text, strict=False):
    """{path: hex} of a checksum file. Comments (# or ;), empty lines and anything that is no entry are left out; with `strict` a line that is
    none of these gives None instead (BSD style, armor, ...: a file that cannot be rewritten without losing it). Split at "\n" only: splitlines() also
    cuts at \r, \x0c, U+2028 and more, which can be part of a name."""
    entries, size = {}, SUM_ALGOS[algo][3]
    for line in text.split("\n"):
        line = line[:-1] if line.endswith("\r") else line
        if not line.strip() or line[0] in "#;":
            continue
        if algo == "crc32":
            m = re.match(r"^(.*\S)\s+([0-9A-Fa-f]{8})\s*$", line)
            if m:
                entries[m[1]] = m[2].lower()
            elif strict:
                return None
            continue
        m = re.match(r"^(\\?)([0-9A-Fa-f]{%d}) [ *](.+)$" % size, line)
        if m:
            path = re.sub(r"\\(.)", lambda e: {"n": "\n", "r": "\r"}.get(e[1], e[1]), m[3]) if m[1] else m[3]
            entries[path] = m[2].lower()
        elif strict:
            return None
    return entries


@dataclass
class Result:
    src: str
    dst: str
    status: str  # ok | copied (waits for its check, only while the job runs) | verified | skipped | failed
    error: str = ""
    size: int = 0
    digest: str = ""  # hex checksum of the verified copy
    kept: bool = False  # a bad copy the late check left in place: a retry replaces it without asking
    source: str = ""  # hex checksum of the source as it was read and of the copy as it was read back: the same for a good copy, different for a bad one
    target: str = ""


def items_for(sources, dest):
    """Pair every source with its target path inside the destination folder."""
    return [(s, os.path.join(dest, os.path.basename(os.path.abspath(s)))) for s in sources]


CLIPBOARD_FILES = ("x-special/gnome-copied-files", "text/uri-list")  # how files lie on the clipboard: Files' own format also says whether they were cut


def tally(paths, stop=lambda: False):
    """(number of files, bytes, {device: room that copies of its files take}) of these files and folders with everything below them; links count
    as themselves, unreadable folders as empty. `stop` is asked once per folder and ends it with an InterruptedError."""
    files, size, room = 0, 0, {}

    def add(info):
        nonlocal size
        size += info.st_size
        room[info.st_dev] = room.get(info.st_dev, 0) + _needs(info, info.st_size)
    for path in paths:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            files += 1
            add(info)
            continue
        for root, dirs, names in os.walk(path):
            if stop():
                raise InterruptedError
            links = [d for d in dirs if os.path.islink(os.path.join(root, d))]  # os.walk lists a link to a folder as a folder
            for name in (*names, *links):
                with contextlib.suppress(OSError):  # gone meanwhile
                    add(os.lstat(os.path.join(root, name)))
                files += 1
    return files, size, room


def parse_clipboard(text):
    """Parse Files' x-special/gnome-copied-files (or a plain URI list) into (op, uris)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    op = "copy"
    if lines and lines[0] in ("copy", "cut"):
        op = "move" if lines.pop(0) == "cut" else "copy"
    return op, lines


def name_key(path):
    """A target path the way lenient filesystems compare names: case (exFAT, NTFS, SMB), trailing dots (FAT, exFAT), NFC/NFD (macOS, ZFS).
    shortcut: an approximation of those rules, and on a strict target it only costs a "(2)"; upgrade if one differs."""
    return re.sub(r"\.+(?=/|$)", "", unicodedata.normalize("NFC", path)).casefold()


def free_name(path, claimed=()):
    """`path` with " (2)", " (3)", … before the extension: the first name that is neither on disk nor in `claimed` (as name_key)."""
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.lexists(f"{stem} ({n}){ext}") or name_key(f"{stem} ({n}){ext}") in claimed:
        n += 1
    return f"{stem} ({n}){ext}"


def find_leftovers(folders, deep=False):
    """The unfinished copies (`name.1f3a9c0d.trustpart`) a hard stop left in `folders`, as sorted (path, size). `deep`: the folders below them too.
    Links are never followed, and a folder is never a leftover. Ask job_running() afterwards: a running job's temp files look the same."""
    found, todo = [], list(folders)
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        if deep:
                            todo.append(entry.path)
                    elif name_key(entry.name).endswith(PART):
                        found.append((entry.path, entry.stat(follow_symlinks=False).st_size))
        except OSError:
            continue  # a folder that cannot be read has nothing to show
    return sorted(set(found))


def remove_leftovers(paths):
    """Deletes what find_leftovers found, after looking at each again. Returns (how many are gone, [(path, error)])."""
    gone, errors = 0, []
    for path in paths:
        try:
            if stat.S_ISDIR(os.lstat(path).st_mode) or not name_key(os.path.basename(path)).endswith(PART):
                raise OSError(errno.EINVAL, _("Not an unfinished copy"))  # changed since it was listed: never delete anything else
            os.unlink(path)
            gone += 1
        except FileNotFoundError:
            gone += 1  # gone already, which is what was wanted
        except OSError as e:
            errors.append((path, e.strerror or str(e)))
    return gone, errors


def _rotational(path):
    """True if path lives on a spinning disk, where parallel copies only add seeks."""
    try:
        dev = os.stat(path).st_dev
        node = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve()
        for d in (node, node.parent):  # partition -> whole disk
            flag = d / "queue" / "rotational"
            if flag.exists():
                return flag.read_text().strip() == "1"
    except OSError:
        pass
    return False  # network, FUSE, btrfs: unknown, parallel is fine


class Clock:
    """Wall-clock seconds during which at least one thread was inside `with clock:`, so parallel workers count once."""

    def __init__(self):
        self.secs, self._n, self._t, self._lock = 0.0, 0, 0.0, threading.Lock()

    def __enter__(self):
        with self._lock:
            if not self._n:
                self._t = time.monotonic()
            self._n += 1

    def __exit__(self, *exc):
        with self._lock:
            self._n -= 1
            if not self._n:
                self.secs += time.monotonic() - self._t


class Job:
    """One copy or move. run() blocks, so call it in a thread and poll the
    public fields (done, total, phase, current, results, failed, finished, fatal)."""

    def __init__(self, items, move=False, verify=True, policy="ask", ask=None, workers=None, algo="crc32", replace=(), dirs=(), sums=None):
        """policy: ask | skip | keep_both | newer | overwrite. algo: a key of ALGOS. replace: targets that are bad copies of an earlier run.
        Besides them only existing files are replaced for which the conflict rule or the user allows it.
        dirs: source folders of that earlier run, which a move empties and removes.
        ask(src, dst) -> (policy, remember) | None; it runs in a worker thread and may block."""
        self.move, self.verify, self.policy, self.ask = move, verify, policy, ask
        self.algo, self.replace, self.dirs = algo, set(replace), list(dirs)
        self._agreed = set(replace)  # what _put may replace. Not `replace` itself: _decide would let a second source with that name through unasked
        self.sums = sums  # None, or a key of SUM_ALGOS: also hash every file for the checksum file; the window can switch it on while the job runs
        self._sums, self.sum_read = {}, 0  # temp path, once it has its name the target -> hex checksum of the file as it was written; bytes read later for files that have none
        self.sum_missed = []  # files the checksum file lacks because they could not be read
        self._hasher = ALGOS[algo]
        self.items = self._checked_items(items)
        self.workers = workers or (1 if any(_rotational(s) or _rotational(os.path.dirname(d))
                                            for s, d in self.items) else 4)
        self.done = self.count = self.size = 0
        self._refused = self._check_count = 0  # results that were there before the first file; the files of step 2
        self.written, self.readback = 0, 0  # bytes written / read back for verification ...
        self.writing, self.reading = Clock(), Clock()  # ... and the time each took: write and read speed
        self._later = 0  # units of the started files that wait for step 2: they are not part of step 1
        self.check_base = 0  # `done` when step 2 began: its progress starts from there
        self._unstarted = self._committed = 0  # progress units: bytes still to start / already promised to started files
        self.late, self.check_pass = [], False  # results changed by phase 2 (the checks); check_pass: that phase is running
        self._skipped = 0  # units of read-backs dropped because verification was switched off: counted done, but no byte moved for them
        self._to_check, self._checks, self._deferred = [], 0, {}  # copies waiting in their temp files for phase 2: (result, source digest, temp path); their bytes; target -> (digest, temp path) (not the source: one source can be in a job twice)
        self._stamps = {}  # a move's temp path, later its target -> _stamp() of its source when it was opened for reading
        self.stage, self.current, self.fatal = "scan", "", ""
        self.phases = {}  # the files in flight: source -> "copy" or "verify". Workers run side by side, so a phase is the file's, not the job's
        self.results, self.files, self.finished = [], [], False  # files: the planned (src, dst, kind, size)
        self._run = threading.Event()
        self._run.set()
        self._cancel = threading.Event()
        self._progress_lock, self._ask_lock, self._claim_lock, self._release_lock = threading.Lock(), threading.Lock(), threading.Lock(), threading.Lock()
        # targets promised to a file of this job: two sources with one name must never meet there.
        # shortcut: kept as name_key(), as exFAT/NTFS/SMB/FAT targets treat "Readme" and "README" (or "x." and "x") as one file; name_key only approximates their rules, upgrade if one differs
        self._claimed = set()
        self._sources = set()  # name_key() of the files this job is yet to read: overwriting one would destroy it before its turn

    def _checked_items(self, items):
        """The (src, dst) pairs as absolute paths. A move onto itself is left out (and listed as skipped), a copy onto itself gets a free name,
        and a folder into itself is refused."""
        checked, self._there = [], []
        for src, dst in items:
            src, dst = os.path.abspath(src), os.path.abspath(dst)
            if os.path.lexists(src) and os.path.lexists(dst) and os.path.samestat(os.lstat(src), os.lstat(dst)):
                if self.move:
                    self._there.append(Result(src, dst, "skipped"))  # already there: nothing to do, and "0 files moved" would not say so
                    continue
                dst = free_name(dst)  # copied onto itself
            real = os.path.realpath(src)
            if not os.path.islink(src) and os.path.isdir(real) and os.path.commonpath([real, os.path.realpath(dst)]) == real:
                raise ValueError(_("Cannot put a folder into itself: {path}").format(path=src))
            checked.append((src, dst))
        return checked

    # --- control -----------------------------------------------------------
    def pause(self):
        self._run.clear()

    def resume(self):
        self._run.set()

    def cancel(self):
        self._cancel.set()
        self._run.set()  # wake paused workers so they can stop

    # every byte is read again when verifying; `verify` may be switched while running, so the total follows it
    passes = property(lambda self: 2 if self.verify else 1)
    # the read-backs of finished copies are promised in `_committed`; switching verification off takes them out of the total at once, so the bar does not jump at the end
    total = property(lambda self: self._committed + self._unstarted * self.passes - (0 if self.verify else self._checks))
    # step 1 ends where the read-backs begin: their units (the waiting copies, and the second pass of files not started) are not part of it
    first_pass = property(lambda self: self.total - ((self._later + self._unstarted * (self.passes - 1)) if self.verify else 0))
    @property
    def step_span(self):
        """`done` at the start and at the end of the step under way: writing, then the read-backs."""
        return (self.check_base, self.total) if self.check_pass else (0, self.first_pass)
    @property
    def _step(self):
        """(done, size) of the step under way, in units."""
        base, end = self.step_span
        done, size = self.done - base, end - base
        if not self.check_pass:  # step 1 is the writing: the read-back that switching verification off drops is no part of it
            done, size = done - self._skipped, size - self._skipped - self._dropping
        return done, size
    @property
    def step_fraction(self):
        """How far the step under way is, 0 to 1: writing, then the read-backs, each from the start."""
        done, size = self._step
        return min(max(done, 0) / size, 1) if size > 0 else 0
    @property
    def step_left(self):
        """Bytes the step under way still has to move: the time remaining follows the bar, which fills per step."""
        done, size = self._step
        return max(size - done, 0)
    @property
    def work(self):
        """(done, left) for the time remaining, in bytes with FILE_COST for every file: thousands of tiny files take time, though they hold next to nothing."""
        written, checked = len(self.results) - self._refused, len(self.late)
        files = self._check_count - checked if self.check_pass else self.count - written
        return self.moved + (written + checked) * FILE_COST, self.step_left + max(files, 0) * FILE_COST
    # the read-backs that files in flight were promised while verification was on and that switching it off will skip: until a file
    # is written they still sit in the total, and would halve the bar
    _dropping = property(lambda self: 0 if self.verify else self._later - self._checks)
    moved = property(lambda self: self.done - self._skipped)  # what really moved, for the speed
    @property
    def phase(self):
        """What the heading says: while files are in flight what they do (writing first), else the stage of the job."""
        now = tuple(self.phases.values())
        return "copy" if "copy" in now else "verify" if now else self.stage
    paused = property(lambda self: not self._run.is_set())
    cancelled = property(lambda self: self._cancel.is_set())
    failed = property(lambda self: sum(r.status == "failed" for r in self.results))

    # --- running -----------------------------------------------------------
    def run(self):
        made = []
        plan = []
        parents = set()  # the folders above the target folders this job had to create
        lock = _job_lock()
        try:
            plan = self._scan(parents)
            plan = self._make_dirs(plan, made)
            if self.move:  # a new folder's name is an entry of its parent (FAT keeps it in the cache): on the disk before any source goes
                for parent in parents | {os.path.dirname(dst) for _src, dst, _times in made}:
                    _sync_dir(parent)
            self.dirs += [src for src, _dst, kind, _size in plan if kind == "dir"]
            files = sorted((p for p in plan if p[2] != "dir"), key=lambda p: (os.path.basename(p[0]).casefold(), p[0]))  # A-Z, as listed
            self.files = files
            self._sources = {name_key(p[0]) for p in files}
            self.count, self._refused = len(files), len(self.results)
            self.size = sum(size for _, _, kind, size in files if kind == "file")  # bytes of data to copy
            self._unstarted = self.size
            self.fatal = self._missing_room(files)  # nothing is written to a target that cannot hold it
            if self.fatal:
                raise Cancelled
            self.stage = "copy"
            with ThreadPoolExecutor(self.workers) as pool:
                list(pool.map(lambda p: self._run_item(*p), files))
            if not self.cancelled:
                self._run_checks()
        except Cancelled:
            pass
        except Exception as e:
            self.fatal = self.fatal or str(e)
        finally:
            self._drop_unchecked()
            self._finish_dirs(plan, made)
            if lock is not None:
                os.close(lock)
            self.finished = True

    def _missing_room(self, files):
        """The error text when the files that are new on the target do not fit there, else "". Files that exist already may be skipped
        or replaced: they are not counted.
        A move counts only the files that come from another filesystem: the others are renamed and need no room. Without this a move to a
        stick that is too small would write until it is full, and a full target throws away every copy that still waits for its check.
        shortcut: a compressing filesystem is not allowed more than it reports free; the per-file reservation still stops that one."""
        if not files:
            return ""
        try:
            target = os.path.dirname(files[0][1])
            there, usage = os.stat(target).st_dev, shutil.disk_usage(target)
            if not usage.total:
                return ""  # reports no size at all (phone over GVFS/SFTP, some FUSE and network shares): free = 0 would mean "full"
            free = usage.free
            # within one filesystem a move renames, and a copy without verification may be a reflink (btrfs, XFS): neither needs the room
            # shortcut: so such a copy is not checked where there are no reflinks (ext4) either; the per-file reservation stops it, and the files written stay
            need = sum(_room(src, size) for src, dst, kind, size in files if kind == "file" and not os.path.lexists(dst)
                       and not ((self.move or not self.verify) and os.lstat(src).st_dev == there))
        except OSError:
            return ""  # a filesystem that cannot say is not a reason to refuse
        if need <= free:
            return ""
        size = GLib.format_size if GLib else str  # core runs without PyGObject, the UI does not
        return _("Not enough space on the target: {need} needed, {free} free").format(need=size(need), free=size(free))

    def _make_dirs(self, plan, made):
        """Creates the folders; one that cannot be created (a file has its name) fails alone, without its content. Returns the plan without those,
        so a move leaves their sources alone."""
        bad = []
        for src, dst, kind, _size in plan:
            if kind == "dir" and not dst.startswith(tuple(bad)) and not os.path.isdir(dst):  # inside a failed folder: no extra line
                try:
                    st = os.stat(src)  # its times now: a move changes them when the files leave
                    os.makedirs(dst, mode=stat.S_IMODE(st.st_mode) | stat.S_IRWXU)  # a private folder is private from the start, and after a cancel
                    made.append((src, dst, (st.st_atime_ns, st.st_mtime_ns)))
                except OSError as e:
                    bad.append(dst + os.sep)
                    self.results.append(Result(src, dst, "failed", _problem(e, dst)))
        return [p for p in plan if not p[1].startswith(tuple(bad)) and not (p[2] == "dir" and p[1] + os.sep in bad)]

    def _finish_dirs(self, plan, made):
        aborted = self.cancelled or self.fatal
        for src, dst, times in reversed(made):
            if aborted:
                with contextlib.suppress(OSError):
                    os.rmdir(dst)  # only succeeds while still empty
            else:
                with contextlib.suppress(OSError):  # best effort: FAT/SMB reject some metadata
                    shutil.copystat(src, dst)
                    os.utime(dst, ns=times)
        if self.move and not aborted:
            for src in sorted(set(self.dirs), key=len, reverse=True):  # inner folders first
                with contextlib.suppress(OSError):
                    os.rmdir(src)  # stays if files were skipped or failed

    def _scan(self, parents):
        """The plan: [(src, dst, kind, size)]. Creates the target folders; `parents` gets the folders they are new entries of."""
        plan = []

        def walk(src, dst):
            self._checkpoint()
            try:
                st = os.lstat(src)
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    plan.append((src, dst, "dir", 0))
                    with os.scandir(src) as it:
                        for e in it:
                            walk(e.path, os.path.join(dst, e.name))
                elif name_key(dst).endswith(PART):  # a leftover of a hard stop: nobody wants a copy of it
                    self.results.append(Result(src, dst, "skipped"))
                elif stat.S_ISLNK(mode):
                    plan.append((src, dst, "link", 0))
                elif stat.S_ISREG(mode):
                    plan.append((src, dst, "file", st.st_size))
                else:
                    self.results.append(Result(src, dst, "failed", _("Not a regular file (device, socket or pipe)")))
            except OSError as e:
                self.results.append(Result(src, dst, "failed", e.strerror or str(e)))

        self.results += self._there
        for src, dst in self.items:
            if not os.path.lexists(src):
                self.results.append(Result(src, dst, "failed", _("Not found")))
                continue
            parents.update(_make_target(os.path.dirname(dst)))
            walk(src, dst)
        return plan

    def _advance(self, n, skipped=0):
        """Move the progress on by n units; negative takes back what a failed attempt had reported. `skipped`: the part of n that no byte moved for."""
        with self._progress_lock:
            self.done += n
            self._skipped += skipped

    def _checkpoint(self):
        """Where a worker waits while paused and stops after cancel(); called before every file and chunk."""
        self._run.wait()
        if self._cancel.is_set():
            raise Cancelled

    def _run_item(self, src, dst, kind, size):
        """Copy, move or skip one planned entry and record its Result. A cancel ends the entry without one."""
        try:
            self._checkpoint()
            if self.fatal:  # the target is full: no further file is started
                raise Cancelled
            verify = self.verify  # this file keeps the choice made now, even if it is switched meanwhile
            weight = size * (2 if verify else 1)
            with self._progress_lock:
                self._unstarted -= size
                self._committed += weight
                self._later += weight - size
            self.current = src
            target = self._resolve(src, dst)
            if target is None:
                self._advance(weight)
                status, error, digest = "skipped", "", ""
            else:
                dst = target
                status, error, digest, dst = self._transfer(src, dst, kind, size, weight, verify)
            source = target = digest  # a copy that passed its check: both sums are the same
        except Cancelled:
            return
        except OSError as e:
            self._advance(weight)
            status, error, digest = "failed", e.strerror or str(e), ""
            source, target = getattr(e, "source", ""), getattr(e, "target", "")  # set by a bad copy: what was read and what was found
        result = Result(src, dst, status, error, size, digest, source=source, target=target)
        self.results.append(result)
        with self._progress_lock:
            if status == "copied":  # written to its temp file and hashed on the way: phase 2 reads it back
                self._to_check.append((result, *self._deferred.pop(dst)))
                self._checks += size
            else:  # nothing waits for step 2
                self._later -= weight - size

    def _run_checks(self):
        """Phase 2, after every file is written: the copies waiting in their temp files are read back and renamed into place when they match,
        and the files copied unchecked, because verification was switched on later, are compared with their sources."""
        late = [r for r in self.results if r.status == "ok" and r.size and self.verify and not self.move]
        if not (self._to_check or late):
            return
        with self._progress_lock:  # the figures are set before the phase shows, so a tick never sees step 2 with step 1's base
            self.check_base, self._check_count = self.done, len(self._to_check) + len(late)
            self._committed += 2 * sum(r.size for r in late)  # source and copy are both read
        if self.verify:  # switched off meanwhile: the waiting copies are put in place unchecked, and there is no step 2 to show
            self.stage, self.check_pass = "verify", True
        with ThreadPoolExecutor(self.workers) as pool:
            list(pool.map(lambda c: self._check_one(*c), list(self._to_check)))
            list(pool.map(self._verify_late, late))

    def _drop_unchecked(self):
        """A cancelled or failed job: copies that were never checked do not get their name, and are no result."""
        unchecked = [c for c in self._to_check if c[0].status == "copied"]  # a check that ran changed the status; looked up once here, not after every file
        for _result, _digest, part in unchecked:
            with contextlib.suppress(OSError):
                os.unlink(part)
        gone = {id(c[0]) for c in unchecked}
        self.results[:] = [r for r in self.results if id(r) not in gone]
        self._to_check.clear()

    def _check_one(self, result, digest, part):
        """Phase 2 for one copy: read the temp file back and put it in place when it matches; a move then removes its source. Only the check
        decides: a bad copy never gets the name, and an older file there stays."""
        try:
            self._checkpoint()
            self.current = result.src
            self.phases[result.src] = "verify"
            self._finish_copy(result, digest, part)
        except Cancelled:
            return  # stays listed: _drop_unchecked removes the temp file
        except OSError as e:
            result.status, result.error = "failed", _problem(e, result.dst)
            with contextlib.suppress(OSError):
                os.unlink(part)
        finally:
            self.phases.pop(result.src, None)
        with self._progress_lock:
            self._checks -= result.size
        self.late.append(result)

    def _finish_copy(self, result, digest, part):
        """The read-back, the retries of a bad copy and the rename of _check_one."""
        again = self._hash(part, self._advance, result.size) if self.verify else None  # None: switched off, nothing to compare
        if again is not None and again != digest:
            os.unlink(part)
            self._advance(-2 * result.size)  # the attempt is taken back, as a retry always started at zero
            for _attempt in range(RETRIES - 1):  # written again with its read-back, as a bad copy always was
                try:
                    result.digest, result.dst = self._copy_once(result.src, result.dst, "file", result.size, True)
                    break
                except OSError as e:
                    error = e.strerror or str(e)
            else:
                self._advance(2 * result.size)
                result.status, result.error = "failed", error if RETRIES > 1 else _("Checksum mismatch after copy")
                result.source, result.target = digest.hex(), again.hex()
                return
        else:
            result.dst = self._put(part, result.dst)
            result.digest = digest.hex() if again is not None else ""
        result.source = result.target = result.digest
        result.status = "verified" if result.digest else "ok"
        if self.move and (problem := self._release(result.src, result.dst)):  # the copy is checked: now the source can go
            result.status, result.error = "failed", problem

    def _verify_late(self, r):
        """The check of a file that was copied unchecked: compare source and copy, and update the result in place."""
        try:
            self._checkpoint()
            self.current = r.src
            self.phases[r.src] = "verify"
            with open(r.dst, "rb") as f:
                self._flush(f)  # written without a flush: the read-back must come from the disk, not the cache
            a, b = self._hash(r.src, self._advance, r.size), self._hash(r.dst, self._advance, r.size)
            if a is None or b is None:
                return  # switched off meanwhile: the file stays copied, unchecked
        except Cancelled:
            return
        except OSError as e:
            r.status, r.error = "failed", e.strerror or str(e)
        else:
            # shortcut: a bad copy that is already in place is reported, not removed; "Retry failed" replaces it (Result.kept)
            if a == b:
                r.status, r.error, r.digest = "verified", "", a.hex()
                r.source = r.target = r.digest
            else:
                r.status, r.error, r.digest, r.kept = "failed", _("Checksum mismatch after copy"), "", True
                r.source, r.target = a.hex(), b.hex()
        finally:
            self.phases.pop(r.src, None)
        self.late.append(r)

    def _resolve(self, src, dst):
        """Final target path for src, or None to skip it. Every target is claimed, so two sources with one name
        (search results, clipboard) keep both instead of silently overwriting each other."""
        target, fresh = self._decide(src, dst)
        if target is None:
            return None
        with self._claim_lock:
            if fresh or name_key(target) in self._claimed:
                target = free_name(target, self._claimed)
            self._claimed.add(name_key(target))
        with contextlib.suppress(FileNotFoundError):
            os.lstat(target)  # a name that is too long for the target fails here, not after the whole file is written
        return target

    def _decide(self, src, dst):
        """(target, needs a new name): the policy applied to what is in the way."""
        exists = os.path.lexists(dst)  # looked at first: a file of this job claims its target before it creates it
        if name_key(dst) in self._claimed:
            return dst, True  # taken by another file of this job: no question to ask, nothing may be overwritten
        if dst in self.replace:
            return dst, False  # our own bad copy from the run before
        if not exists:
            return dst, False
        if name_key(dst) in self._sources:
            return dst, True  # a source of this job lies there (a folder moved into itself, say): beside it, never over it
        if os.path.isdir(dst) and not os.path.islink(dst):
            raise IsADirectoryError(errno.EISDIR, _("A folder with this name already exists"))
        s, d = os.lstat(src), os.lstat(dst)
        with self._ask_lock:  # one dialog at a time, and "apply to all" must hold for the next waiter
            self._checkpoint()  # a Cancel while this worker waited for the lock must not open another dialog
            policy = self.policy
            if policy == "ask":
                answer = self.ask(src, dst) if self.ask else None
                policy, remember = answer or ("skip", False)
                if remember:
                    self.policy = policy
        if policy == "cancel":
            self.cancel()
            raise Cancelled
        if policy == "skip":
            return None, False
        if policy == "newer":  # with the conflict dialog's tolerance: FAT, exFAT and NTFS round the time down, so a copy there does not count as older
            age = s.st_mtime_ns - d.st_mtime_ns  # within it a different size still counts, but only when the target is not the newer one:
            update = age >= TIME_FUZZ_NS or (0 <= age < TIME_FUZZ_NS and s.st_size != d.st_size)  # a rounded copy is never newer than its source
            if not update:
                return None, False
        if policy == "keep_both":
            return dst, True
        self._agreed.add(dst)
        return dst, False

    # --- the checksum file: collected after the job, the window and the terminal decide what goes in -----------------------------
    def sum_files(self):
        """The finished regular files of this job, which a checksum file can list."""
        return [r for r in self.results if r.status in ("ok", "verified") and os.path.isfile(r.dst) and not os.path.islink(r.dst)]

    def sum_gap(self):
        """(the finished files that have no checksum for the file, their bytes): copied before it was switched on, or only renamed."""
        gap = [r for r in self.sum_files() if r.dst not in self._sums]
        return gap, sum(r.size for r in gap)

    def sum_target(self):
        """(the folder the paths in the file are relative to, the file's path): in the target folder, named as HashTally names its own."""
        base = os.path.commonpath([os.path.dirname(dst) for _src, dst in self.items])
        _hasher, several, ending, _size = SUM_ALGOS[self.sums]
        return base, os.path.join(base, several if len(self.items) > 1 else os.path.basename(self.items[0][1]) + ending)

    def sum_entries(self, read_gap):
        """{path relative to the target folder: hex}, sorted: the files that have a checksum, and with `read_gap` the others too, read from their copies
        (progress in sum_read; a file that cannot be read is left out and named in sum_missed). Call it from a thread when the gap is big; cancel()
        ends it with Cancelled."""
        base = self.sum_target()[0]
        files = self.sum_files()
        found = {os.path.relpath(r.dst, base): self._sums[r.dst] for r in files if r.dst in self._sums}
        if read_gap:
            def read(r):
                try:
                    return os.path.relpath(r.dst, base), self._sum_of(r.dst)
                except OSError:
                    self.sum_missed.append(os.path.relpath(r.dst, base))
                    return None
            self.sum_missed = []
            with ThreadPoolExecutor(self.workers) as pool:
                try:
                    found.update(x for x in pool.map(read, self.sum_gap()[0]) if x)
                except KeyboardInterrupt:  # the pool waits for its threads: they must stop first
                    self.cancel()
                    raise
        return dict(sorted(found.items(), key=lambda kv: kv[0].casefold()))

    def _sum_of(self, path):
        h = SUM_ALGOS[self.sums][0]()
        with open(path, "rb") as f:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)  # from the disk, as a read-back is
            while data := f.read(CHUNK):
                if self.cancelled:  # not _checkpoint: a pause pressed in the job's last moment would hold this for ever
                    raise Cancelled
                h.update(data)
                with self._progress_lock:
                    self.sum_read += len(data)
        return h.digest().hex()

    def sum_existing(self):
        """(path, {entries}, mtime) of the checksum file that is in the way, else None."""
        path = self.sum_target()[1]
        try:
            st = os.stat(path)
            return path, parse_sums(self.sums, Path(path).read_text(encoding="utf-8", errors="surrogateescape")), st.st_mtime
        except OSError:
            return None

    def write_sums(self, entries, how="keep_both"):
        """Writes the checksum file and returns its path. `how` if one is there already: update (its entries for these files are replaced, the
        others stay), keep_both (a free name), overwrite. It is written to a temp file and renamed, so a crash leaves the old one."""
        refuse_sfv_names(self.sums, entries)
        path = self.sum_target()[1]
        if os.path.lexists(path):
            if path in {r.dst for r in self.sum_files()}:  # a file this job copied or moved is in the way: it is the user's, whatever the policy says
                how = "keep_both"
            if how == "update":
                old = parse_sums(self.sums, Path(path).read_text(encoding="utf-8", errors="surrogateescape"), strict=True)
                if old is None:  # a line that is no entry (BSD style, armor, ...) would be lost: a file of its own instead
                    how = "keep_both"
                else:
                    # "./a" (as `find` writes it) and "a" are one file: a stale line of the other spelling would fail the next check
                    entries = {**{p: digest for p, digest in old.items() if p in entries or os.path.normpath(p) not in entries}, **entries}
            if how == "keep_both":
                path = free_name(path)
        part = _temp_path(path)
        try:
            with open(part, "x", encoding="utf-8", newline="\n", errors="surrogateescape") as f:
                f.write(format_sums(self.sums, entries))
                f.flush()
                os.fsync(f.fileno())
            while True:
                try:
                    rename(part, path, how in ("update", "overwrite"))
                    break
                except FileExistsError:  # appeared since the look above, from another job for example
                    path = free_name(path)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(part)
            raise
        return path

    def _transfer(self, src, dst, kind, size, weight, verify):
        """Returns (status, error, digest, target): the target is another name when a file has appeared at `dst`. Only Cancelled escapes."""
        if self.move:
            renamed = self._rename(src, dst, weight)
            if renamed:
                return renamed
        error = ""
        for _attempt in range(RETRIES):
            try:
                digest, dst = self._copy_once(src, dst, kind, size, verify, defer=verify)
                break
            except OSError as e:
                error = _problem(e, dst)
                if e.errno in FULL:  # no cancel: the copies that are written still get their check and their name, as they would without verification
                    self.fatal = error
                    self._advance(weight)
                    return "failed", error, "", dst
        else:
            self._advance(weight)
            return "failed", error, "", dst
        if dst in self._deferred:  # checked in phase 2, which also removes the source of a move
            return "copied", "", "", dst
        if self.move and (problem := self._release(src, dst)):
            return "failed", problem, "", dst
        return ("verified" if digest else "ok"), "", digest, dst

    def _put(self, path, dst):
        """Gives a finished temp file, or the source of a move, its name and returns that name. A file that has appeared at `dst` since the
        conflict check, which may be hours ago, stays: the new one goes beside it as "name (2)"."""
        target = dst
        while True:
            try:
                rename(path, target, dst in self._agreed)
                break
            except FileExistsError:
                with self._claim_lock:
                    target = free_name(dst, self._claimed)
                    self._claimed.add(name_key(target))
        for known in (self._sums, self._stamps):
            if path in known:
                known[target] = known.pop(path)
        return target

    def _release(self, src, dst):
        """The end of a move that copied: the source goes only once the copy's name is on the disk, and only while it is
        still the file that was read. Returns why it stays, or "" when it is gone."""
        try:
            _sync_dir(os.path.dirname(dst))  # never drop this for speed: without it a crash after the unlink can leave the copy only as a temp file
            read = self._stamps.pop(dst, None)  # None: a link, no data was read
            # one at a time: a source that is in the job twice is removed by one worker while the other looks at it, and a file being
            # removed shows a new ctime for a moment. Gone already: that is what a move wants
            with self._release_lock, contextlib.suppress(FileNotFoundError):
                if read and read != _stamp(os.lstat(src)):  # saved by an app after it was read (phase 2 can come hours later)
                    return _("Copied, but the source was kept: it was changed after it was read")
                os.unlink(src)
        except OSError as e:
            return _("Copied, but the source could not be removed: {error}").format(error=e.strerror)
        return ""

    def _rename(self, src, dst, weight):
        """A move within one filesystem is a rename: instant, nothing to verify. Returns the result of _transfer,
        or None where a copy is needed (another filesystem)."""
        try:
            dst = self._put(src, dst)
        except OSError as e:
            if e.errno == errno.EXDEV:
                return None
            self._advance(weight)
            return "failed", e.strerror or str(e), "", dst
        self._advance(weight)
        return "ok", "", "", dst

    def _copy_once(self, src, dst, kind, size, verify, defer=False):
        """One attempt at the copy; returns its checksum and its name, as _copy does. A failed attempt takes back the progress it reported, so a retry starts at zero."""
        got, skipped = [0], [0]

        def tick(n, skip=False):
            got[0] += n
            skipped[0] += n if skip else 0
            self._advance(n, n if skip else 0)

        try:
            return self._copy(src, _temp_path(dst), dst, kind, size, verify, tick, defer)
        except OSError:
            self._advance(-got[0], -skipped[0])
            raise

    def _copy(self, src, part, dst, kind, size, verify, tick, defer=False):
        """Write to a temp file, verify, then rename into place: a cancel, crash or bad
        copy never leaves a half-written file under the real name or damages an old one.
        With `defer` the read-back and the rename are left to phase 2 (_deferred holds the source digest).
        Returns the hex checksum, or "" when nothing was hashed, and the name the copy got (see _put)."""
        hexdigest = ""
        try:
            if kind == "link":
                try:
                    os.symlink(os.readlink(src), part)
                except OSError as e:
                    if e.errno in (errno.EPERM, errno.EOPNOTSUPP):  # what FAT and exFAT answer; shortcut: a locked folder says EPERM too, the text then misleads
                        raise OSError(e.errno, _("The target file system cannot store links")) from e
                    raise
            else:
                self.phases[src] = "copy"
                digest = self._write(src, part, size, verify, tick)
                if digest and not self.verify:  # switched off while this file was written: skip its read-back
                    tick(size, True)  # the pass was promised in the progress total; no byte moves for it
                elif digest and defer:
                    self._deferred[dst] = digest, part
                elif digest:
                    self.phases[src] = "verify"
                    again = self._hash(part, tick, size)
                    if again == digest:
                        hexdigest = digest.hex()
                    elif again is not None:  # None: switched off during the read-back, the file counts as copied without a check
                        bad = OSError(errno.EIO, _("Checksum mismatch after copy"))
                        bad.source, bad.target = digest.hex(), again.hex()  # the failed row shows both
                        raise bad
                with contextlib.suppress(OSError):  # best effort: FAT/SMB reject some metadata
                    shutil.copystat(src, part)
                    self._drop_foreign_ids(src, part)
                if dst in self._deferred:
                    return "", dst  # phase 2 checks the temp file and renames it
            dst = self._put(part, dst)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(part)
            raise
        finally:
            self.phases.pop(src, None)
        return hexdigest, dst

    @staticmethod
    def _drop_foreign_ids(src, part):
        """A set-user-ID or set-group-ID program of somebody else must not run with the rights of whoever copied it: cp -p drops these bits too."""
        old, new = os.stat(src), os.stat(part)
        if new.st_mode & (stat.S_ISUID | stat.S_ISGID) and (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
            os.chmod(part, stat.S_IMODE(new.st_mode) & ~(stat.S_ISUID | stat.S_ISGID))

    @staticmethod
    def _flush(f, needed=True):
        """Puts a file's data on the disk. `needed`: verifying (the read-back must not come from the cache) and moving (the source goes next) fail on
        a target that cannot flush (some FUSE/SMB mounts). shortcut: a plain copy is trusted there as unflushed, upgrade if one loses data."""
        f.flush()
        try:
            (os.fdatasync if needed else os.fsync)(f.fileno())
        except OSError as e:
            if e.errno not in UNSUPPORTED:
                raise
            if needed:
                raise OSError(errno.ENOTSUP, _("The target cannot confirm that the data is on the disk, which verifying and moving need")) from e

    def _write(self, src, part, size, verify, tick):
        main = self._hasher() if verify else None
        side = SUM_ALGOS[self.sums][0]() if self.sums else None  # this file keeps the choice made now
        h = _Tee(main, side) if side else main  # with a checksum file there is no reflink and no kernel copy: the bytes must be seen
        # created with the source's rights (less the umask), as cp does: a private file must not be readable by others while it is written
        with open(src, "rb") as fi, open(part, "xb", opener=lambda path, flags: os.open(path, flags, os.fstat(fi.fileno()).st_mode & 0o777)) as fo:
            if self.move:
                self._stamps[part] = _stamp(os.fstat(fi.fileno()))
            if h is None:  # speed boost: instant reflink on btrfs/XFS
                try:
                    fcntl.ioctl(fo.fileno(), FICLONE, fi.fileno())
                    tick(size)
                    self._written(size)
                    return None
                except OSError:
                    pass  # no reflink here, copy normally
            sparse = _data_extents(fi.fileno())
            if sparse:  # holes stay holes: only the parts with data are read and written, each at its place
                self._pump_sparse(fi, fo, tick, h, bool(main or self.move), *sparse)
            else:
                reserved = _reserve(fo.fileno(), size)
                self._pump(fi, fo, tick, h, bool(main or self.move))
                if reserved:
                    fo.truncate()  # the source may have shrunk since it was measured: no zeros at the end
            if not (main or self.move):  # verifying and moving: _pump has put every byte on the target already, a second flush only costs time
                with self.writing:  # "done" means on the target: a failing disk must not pass as a copy
                    self._flush(fo, needed=False)
        if side:
            self._sums[part] = side.digest().hex()
        return main.digest() if main else None

    def _pump(self, fi, fo, tick, h, syncing):
        self._copy_range(fi, fo, tick, h, syncing)

    def _pump_sparse(self, fi, fo, tick, h, syncing, extents, size):
        """_pump for a file with holes. `extents` are its parts with data; what lies between them is a hole and stays one on the target (the file is
        cut to its length at the end, which makes the last hole). The checksums see a hole as the zeros it reads as, and the progress takes a hole
        as done at once, like a skipped part: no byte moves for it."""
        zeros, pos = bytes(CHUNK), 0

        def hole(n):
            while n > 0:
                self._checkpoint()
                m = min(n, CHUNK)
                if h:
                    h.update(zeros[:m])
                tick(m, True)
                n -= m

        for start, length in extents:
            hole(start - pos)
            _reserve(fo.fileno(), length, start)  # this part only: the holes must not be claimed
            fi.seek(start)
            fo.seek(start)
            self._copy_range(fi, fo, tick, h, syncing, length)
            pos = start + length
            if fo.tell() < pos:  # the source shrank since its parts were found: no zeros for what was not there
                pos = size = fo.tell()
                break
        hole(size - pos)
        fo.truncate(size)
        if syncing:  # the last hole is made here, after the last flush: a move deletes the source next
            self._flush(fo)

    def _copy_range(self, fi, fo, tick, h, syncing, left=None):
        """Copies fi to fo, to the end of fi or, with `left`, that many bytes. Verifying and moving flush in small steps and at the end, so a byte counts as done when it is on the target (a move deletes the source next, a verify reads the copy back). A plain copy fills the cache at full speed (the graph shows that) and _write flushes once at the end."""
        kernel = h is None and left is None and hasattr(os, "copy_file_range")  # in-kernel copy skips userspace (Linux only); hashing needs to see the bytes
        # syncing: _write flushes in these cases anyway (verifying, moving)
        pending, step, last = 0, SYNC_MIN, time.monotonic()
        while True:
            self._checkpoint()
            synced = False
            with self.writing:  # only the I/O: a pause does not count
                if kernel:
                    try:
                        n = os.copy_file_range(fi.fileno(), fo.fileno(), CHUNK)
                    except OSError as e:
                        if e.errno not in NO_KERNEL_COPY:
                            raise
                        kernel = False
                        continue
                else:
                    data = fi.read(CHUNK if left is None else min(CHUNK, left))
                    n = len(data)
                    if h:
                        h.update(data)
                    fo.write(data)
                if left is not None:
                    left -= n
                end = not n or left == 0
                pending += n
                if syncing and pending and (pending >= step or end):
                    self._flush(fo)
                    synced = True
            if synced:
                now = time.monotonic()
                step = int(min(max(pending / max(now - last, 0.001) * 0.2, SYNC_MIN), SYNC_MAX))
                last = now
            if pending and (synced or not syncing):
                tick(pending)
                self._written(pending)
                pending = 0
            if end:
                return

    def _written(self, n):
        with self._progress_lock:
            self.written += n

    def _hash(self, path, tick, size=None):
        """The checksum of a file. With `size`, the read-back of a fresh copy: when verification is switched off meanwhile
        it stops at once, counts the unread rest as done and returns None."""
        h, read = self._hasher(), 0
        with open(path, "rb") as f:
            # DONTNEED drops only clean pages: the fsync every copy gets before its read-back is what sends this read to the disk
            # (measured with mincore on ext4: 0 pages left after fsync, all of them without). Never drop that fsync for speed.
            # shortcut: NFS/SMB/FUSE client caches and a drive's own write cache may still answer; no cure without O_DIRECT, which tmpfs and FUSE refuse
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            sparse = _data_extents(f.fileno())
            parts, zeros = [(0, None, False)], bytes(CHUNK)  # (where to start, how much (None: to the end), whether it is a hole)
            if sparse:  # holes are not read: they hash as the zeros they read as, and count as done at once, but not as speed
                extents, length = sparse
                parts, pos = [], 0
                for start, count in extents:
                    if start > pos:
                        parts.append((pos, start - pos, True))
                    parts.append((start, count, False))
                    pos = start + count
                if length > pos:
                    parts.append((pos, length - pos, True))
            for start, left, is_hole in parts:
                f.seek(start)
                while left is None or left > 0:
                    self._checkpoint()
                    if size is not None and not self.verify:
                        rest = max(size - read, 0)
                        tick(rest, rest)  # skipped: no byte moves for it
                        return None
                    if is_hole:
                        data = zeros[:min(left, CHUNK)]
                    else:
                        with self.reading:
                            data = f.read(CHUNK if left is None else min(CHUNK, left))
                        if not data:
                            break
                    h.update(data)
                    read += len(data)
                    tick(len(data), len(data) if is_hole else 0)
                    if left is not None:
                        left -= len(data)
                    if not is_hole:
                        with self._progress_lock:
                            self.readback += len(data)
            return h.digest()
