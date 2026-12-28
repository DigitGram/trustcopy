# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DigitGram
"""Self-check for src/core.py, src/i18n.py and po/de.po. Run: python3 tests/test_core.py"""
import ast
import contextlib
import ctypes
import errno
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
import cli  # noqa: E402
import core  # noqa: E402
import desktop  # noqa: E402
import i18n  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dst = Path(tmp.name, "src"), Path(tmp.name, "dst")
        self.src.mkdir()
        self.dst.mkdir()

    def write(self, rel, data, base=None):
        p = Path(base or self.src, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def job(self, sources, job_class=core.Job, **kw):
        job = job_class(core.items_for([str(s) for s in sources], str(self.dst)), **kw)
        job.run()
        return job

    def status(self, job):
        return {Path(r.src).name: r.status for r in job.results}

    def assertClean(self):
        self.assertEqual(list(self.dst.rglob("*" + core.PART)), [])


class Corrupting(core.Job):
    """Verification fails the first `bad` times, as if the disk returned wrong data."""
    bad = 1

    def _hash(self, path, tick, size=None):
        type(self).bad -= 1
        if type(self).bad < 0:
            return super()._hash(path, tick, size)
        tick(size or 0)  # the read-back happened, it just returned the wrong data
        return b"wrong"


class CopyTests(Base):
    def test_tree_is_copied_and_verified(self):
        big = os.urandom(9 << 20)  # crosses chunk boundaries
        self.write("a/one.txt", b"hello")
        self.write("a/b/two.bin", big)
        (self.src / "a/empty").mkdir()
        os.symlink("one.txt", self.src / "a/link")
        job = self.job([self.src / "a"])
        self.assertEqual((self.dst / "a/b/two.bin").read_bytes(), big)
        self.assertEqual((self.dst / "a/one.txt").read_bytes(), b"hello")
        self.assertTrue((self.dst / "a/empty").is_dir())
        self.assertEqual(os.readlink(self.dst / "a/link"), "one.txt")
        self.assertEqual(self.status(job), {"one.txt": "verified", "two.bin": "verified", "link": "ok"})
        self.assertEqual((job.done, job.failed, job.finished), (job.total, 0, True))
        self.assertClean()

    def test_every_checksum_algorithm_verifies(self):
        data = os.urandom(3 << 20)
        for algo in core.ALGOS:
            with self.subTest(algo=algo):
                f = self.write(f"{algo}.bin", data)
                job = self.job([f], algo=algo)
                self.assertEqual(self.status(job), {f"{algo}.bin": "verified"})
                self.assertEqual(job.size, len(data))

    def test_crc32_notices_corruption(self):
        class Flip(core.Job):
            def _write(self, src, part, size, verify, tick):
                digest = super()._write(src, part, size, verify, tick)
                with open(part, "r+b") as f:  # a bit flips on its way to the disk
                    f.write(b"\xff")
                return digest

        f = self.write("f.bin", b"\x00" * 4096)
        job = self.job([f], job_class=Flip, algo="crc32")
        self.assertEqual(self.status(job), {"f.bin": "failed"})
        self.assertFalse((self.dst / "f.bin").exists())
        self.assertClean()

    def test_each_step_has_its_own_progress(self):
        seen = []

        class Watch(core.Job):
            def _run_checks(self):
                seen.append(("end of step 1", self.step_fraction, self.first_pass * 2 == self.total))
                super()._run_checks()

            def _transfer(self, *a):
                result = super()._transfer(*a)
                seen.append(("written", self.step_fraction, True))  # a file written but not yet registered: the writing of everything started is done
                return result

            def _check_one(self, *a):
                seen.append(("start of step 2", self.step_fraction, True))
                super()._check_one(*a)

        self.write("a.bin", os.urandom(300_000))
        self.write("b.bin", os.urandom(200_000))
        job = self.job([self.src / "a.bin", self.src / "b.bin"], job_class=Watch, workers=1)
        self.assertAlmostEqual(seen[0][1], 300 / 500)  # not 0.3: the first file's read-back is no part of step 1
        self.assertEqual(seen[1], ("written", 1.0, True))
        self.assertEqual(seen[2], ("end of step 1", 1.0, True))  # writing is half of the units
        self.assertEqual(seen[3], ("start of step 2", 0.0, True))
        self.assertEqual(job.work, (2 * 500_000 + 4 * core.FILE_COST, 0))  # two files, each written and read back
        self.assertEqual((job.step_fraction, job.step_left), (1.0, 0))  # the time remaining counts the step in view, not the whole job
        self.assertEqual(self.job([self.write("c.bin", b"c" * 99)], verify=False).step_fraction, 1.0)
        moved = self.job([self.write("d.bin", b"d" * 99)], move=True)  # a rename waits for no step 2
        self.assertEqual((moved.first_pass, moved.step_fraction), (moved.total, 1.0))

    def test_the_work_left_counts_the_files_of_the_step(self):
        seen = []

        class Watch(core.Job):
            def _transfer(self, *a):
                seen.append((self.check_pass, self.work[1]))
                return super()._transfer(*a)

            def _check_one(self, *a):
                seen.append((self.check_pass, self.work[1]))
                super()._check_one(*a)

        files = [self.write("a", b"a" * 1000), self.write("b", b"b" * 10)]
        self.job([self.src / "gone", *files], job_class=Watch, workers=1)  # the refused one is no file of the job
        cost = core.FILE_COST
        self.assertEqual(seen, [(False, 1010 + 2 * cost), (False, 10 + cost), (True, 1010 + 2 * cost), (True, 10 + cost)])

    def test_copy_without_verify(self):
        data = os.urandom(5 << 20)
        f = self.write("f.bin", data)
        job = self.job([f], verify=False)
        self.assertEqual((self.dst / "f.bin").read_bytes(), data)
        self.assertEqual(self.status(job), {"f.bin": "ok"})
        self.assertEqual(job.done, job.total)

    def test_metadata_is_kept(self):
        f = self.write("f.txt", b"x")
        os.utime(f, (1_000_000_000, 1_000_000_000))
        self.job([f])
        self.assertEqual(int((self.dst / "f.txt").stat().st_mtime), 1_000_000_000)

    def test_bad_copy_is_retried(self):
        Corrupting.bad = 1
        f = self.write("f.txt", b"data" * 1000)
        job = self.job([f], job_class=Corrupting)
        self.assertEqual(self.status(job), {"f.txt": "verified"})
        self.assertEqual(job.done, job.total)  # failed attempt was rolled back
        self.assertTrue(job.results[0].source and job.results[0].source == job.results[0].target == job.results[0].digest)  # a good copy: one sum, twice
        self.assertClean()

    def test_permanently_bad_copy_fails_and_keeps_old_file(self):
        Corrupting.bad = 99
        old = self.write("f.txt", b"old", base=self.dst)
        os.utime(old, (1, 1))
        f = self.write("f.txt", b"new content")
        job = self.job([f], job_class=Corrupting, policy="overwrite")
        self.assertEqual(self.status(job), {"f.txt": "failed"})
        r = job.results[0]
        self.assertTrue(r.source and r.target and r.source != r.target and not r.digest)  # a bad copy shows both sums, so one can compare them
        self.assertEqual(old.read_bytes(), b"old")
        self.assertClean()

    def test_folder_into_itself_is_refused(self):
        self.write("a/x", b"1")
        with self.assertRaises(ValueError):
            core.Job(core.items_for([str(self.src / "a")], str(self.src / "a")))

    def test_a_move_onto_itself_is_listed_as_skipped(self):
        f = self.write("a.txt", b"a")
        job = core.Job(core.items_for([str(f)], str(self.src)), move=True)  # into the folder it is in
        job.run()
        self.assertEqual(([(r.src, r.status) for r in job.results], f.read_bytes(), job.fatal), ([(str(f), "skipped")], b"a", ""))

    def test_copy_onto_itself_keeps_both(self):
        f = self.write("x.txt", b"1")
        core.Job(core.items_for([str(f)], str(self.src))).run()
        self.assertEqual((self.src / "x (2).txt").read_bytes(), b"1")

    def test_unreadable_file_fails_alone(self):
        self.write("ok.txt", b"1")
        bad = self.write("bad.txt", b"2")
        bad.chmod(0)
        if os.access(bad, os.R_OK):
            self.skipTest("running as root, chmod 0 does not block reads")
        job = self.job([self.src / "ok.txt", bad])
        self.assertEqual(self.status(job), {"ok.txt": "verified", "bad.txt": "failed"})

    def test_disk_full_stops_the_job(self):
        f = self.write("f.txt", b"1")
        with mock.patch.object(core.Job, "_write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            job = self.job([f])
        self.assertEqual(job.fatal, "No space left on device")
        self.assertClean()


class ReservationTests(Base):
    def test_a_target_that_fills_up_keeps_the_files_that_fit(self):
        class Full(core.Job):
            def _write(self, src, part, size, verify, tick):
                if Path(src).name >= "f7":  # the room ends here; "f9" must not even be tried
                    tried.append(Path(src).name)
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return super()._write(src, part, size, verify, tick)

        for kw in ({}, {"move": True}, {"verify": False}):
            with self.subTest(kw=kw), CrossDevice():
                tried, files = [], [self.write(f"f{i}", b"x" * 1000) for i in range(10)]
                job = self.job(files, job_class=Full, workers=1, policy="overwrite", **kw)
                done = "ok" if kw.get("verify") is False else "verified"
                self.assertEqual((job.fatal, tried), (os.strerror(errno.ENOSPC), ["f7"]))
                self.assertEqual(self.status(job), {**{f"f{i}": done for i in range(7)}, "f7": "failed"})
                self.assertEqual(sorted(p.name for p in self.dst.iterdir()), [f"f{i}" for i in range(7)])  # checked and named, not thrown away
                self.assertEqual([f.exists() for f in files], [not kw.get("move")] * 7 + [True] * 3)  # a move lets go of what arrived, nothing else

    def refuse(self, code):
        def fallocate(fd, mode, offset, length):
            ctypes.set_errno(code)
            return -1
        return mock.patch.object(core, "_fallocate", fallocate)

    def test_a_full_target_stops_before_a_byte_is_written(self):
        f = self.write("big.bin", b"x" * 100_000)
        with self.refuse(errno.ENOSPC):
            job = self.job([f], workers=1)
        self.assertEqual((job.fatal, job.written), ("No space left on device", 0))
        self.assertClean()

    def test_a_target_that_reports_no_size_is_not_refused(self):  # phone mounted by GSConnect: statvfs is all zeros
        f = self.write("a.bin", b"x" * 1000)
        with mock.patch.object(core.shutil, "disk_usage", return_value=types.SimpleNamespace(total=0, free=0)):
            job = self.job([f])
        self.assertEqual((job.fatal, [r.status for r in job.results]), ("", ["verified"]))

    def test_a_target_too_small_for_the_job_gets_nothing(self):
        files = [self.write(f"{i}.bin", b"x" * 1000) for i in range(3)]
        self.write("0.bin", b"old", base=self.dst)  # exists already: skipped or replaced, so not counted

        def free(n):
            return mock.patch.object(core.shutil, "disk_usage", return_value=types.SimpleNamespace(total=10**12, free=n))
        with free(1999):
            job = self.job(files, policy="skip")
        self.assertTrue(job.fatal.startswith("Not enough space"), job.fatal)
        self.assertEqual((job.results, os.listdir(self.dst)), ([], ["0.bin"]))
        with free(2000):
            job = self.job(files, policy="skip")
        self.assertEqual((job.fatal, sorted(os.listdir(self.dst))), ("", ["0.bin", "1.bin", "2.bin"]))
        with free(0):  # a move may be a rename: no room needed
            self.assertEqual(self.job([self.write("m.bin", b"x")], move=True).fatal, "")

    def test_a_move_to_another_filesystem_that_is_too_small_gets_nothing(self):
        here = os.stat(self.src).st_dev
        other = next((d for d in ("/dev/shm", "/var/tmp", "/tmp") if os.path.isdir(d) and os.access(d, os.W_OK) and os.stat(d).st_dev != here), None)
        if not other:
            self.skipTest("no second filesystem to move to")
        tmp = tempfile.TemporaryDirectory(dir=other)
        self.addCleanup(tmp.cleanup)
        self.dst = Path(tmp.name)
        files = [self.write(f"{i}.bin", b"x" * 1000) for i in range(3)]
        with mock.patch.object(core.shutil, "disk_usage", return_value=types.SimpleNamespace(total=10**12, free=2999)):
            job = self.job(files, move=True)
        self.assertTrue(job.fatal.startswith("Not enough space"), job.fatal)
        self.assertEqual((job.written, os.listdir(self.dst), all(f.exists() for f in files)), (0, [], True))
        with mock.patch.object(core.shutil, "disk_usage", return_value=types.SimpleNamespace(total=10**12, free=3000)):
            job = self.job(files, move=True)
        self.assertEqual((job.fatal, set(self.status(job).values()), any(f.exists() for f in files)), ("", {"verified"}, False))

    def test_a_copy_that_may_be_a_reflink_is_not_refused_for_room(self):
        f = self.write("a.bin", b"x" * 1000)  # source and target are on one filesystem here
        with mock.patch.object(core.shutil, "disk_usage", return_value=types.SimpleNamespace(total=10**12, free=0)):
            self.assertEqual(self.job([f], verify=False).fatal, "")  # btrfs and XFS share the blocks: no room needed
            (self.dst / "a.bin").unlink()
            self.assertTrue(self.job([f], verify=True).fatal.startswith("Not enough space"))  # verifying writes every byte

    def test_a_moved_folder_keeps_its_date(self):
        for move in (True, False):
            with self.subTest(move=move):
                self.write("album/a.jpg", b"x")
                os.utime(self.src / "album", (1_000_000_000, 1_000_000_000))
                with CrossDevice():
                    self.job([self.src / "album"], move=move)
                self.assertEqual(int((self.dst / "album").stat().st_mtime), 1_000_000_000)  # not the moment its files left
                shutil.rmtree(self.dst / "album")

    def test_a_full_quota_stops_the_job_like_a_full_disk(self):
        files = [self.write(f"{i}.bin", b"x" * 1000) for i in range(3)]
        with mock.patch.object(core.Job, "_write", side_effect=OSError(errno.EDQUOT, "Disk quota exceeded")) as write:
            job = self.job(files, workers=1)
        self.assertEqual((job.fatal, write.call_count), ("Disk quota exceeded", 1))  # not three attempts for each of the files
        with self.refuse(errno.EDQUOT):
            self.assertEqual(self.job(files, workers=1).fatal, os.strerror(errno.EDQUOT))

    def test_a_file_too_big_for_the_filesystem_fails_before_a_byte_is_written(self):
        big, small = self.write("big.bin", b"x" * 100_000), self.write("small.bin", b"x")  # FAT32 refuses to reserve more than 4 GiB

        def fallocate(fd, mode, offset, length):
            if length < 50_000:
                return 0
            ctypes.set_errno(errno.EFBIG)
            return -1
        with mock.patch.object(core, "_fallocate", fallocate):
            job = self.job([big, small], workers=1)
        self.assertEqual((job.fatal, job.written, self.status(job)), ("", 1, {"big.bin": "failed", "small.bin": "verified"}))  # only that file: smaller ones still fit
        self.assertEqual(job.results[0].error, os.strerror(errno.EFBIG))
        self.assertClean()

    def test_a_private_file_is_never_readable_by_others_while_it_is_written(self):
        modes = []

        class Watch(core.Job):
            def _pump(self, fi, fo, tick, h, syncing):
                modes.append(stat.S_IMODE(os.fstat(fo.fileno()).st_mode))
                return super()._pump(fi, fo, tick, h, syncing)

        f = self.write("secret.key", b"x" * 1000)
        f.chmod(0o600)
        for verify in (True, False):
            with mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):  # a reflink would skip the writing
                self.job([f], job_class=Watch, verify=verify, policy="overwrite")
        self.assertEqual((modes, stat.S_IMODE((self.dst / "secret.key").stat().st_mode)), ([0o600, 0o600], 0o600))

    def test_where_the_filesystem_cannot_reserve_the_copy_goes_on(self):
        f = self.write("a.bin", b"x" * 100_000)
        for code in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
            with self.subTest(code=code), self.refuse(code):
                job = self.job([f], workers=1, policy="overwrite")
                self.assertEqual((job.fatal, self.status(job)), ("", {"a.bin": "verified"}))

    def test_the_room_is_claimed_without_growing_the_file(self):
        # mode 0 would make FAT write the whole file full of zeros before the first byte of data
        modes = []

        def fallocate(fd, mode, offset, length):
            modes.append(mode)
            return 0

        with mock.patch.object(core, "_fallocate", fallocate):
            self.assertTrue(core._reserve(0, 100))
        self.assertEqual(modes, [1])  # FALLOC_FL_KEEP_SIZE, written out so the constant cannot drift with its test

    def test_a_source_that_shrank_leaves_no_zeros_at_the_end(self):
        f = self.write("a.bin", b"x" * 1000)
        job = core.Job([])
        for verify in (True, False):
            part = str(self.dst / f"a{verify}.part")
            with mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):  # no reflink: it would skip the reservation
                job._write(str(f), part, 1_000_000, verify, lambda n: None)  # measured before it shrank
            self.assertEqual(Path(part).read_bytes(), b"x" * 1000)
            self.assertLess(os.stat(part).st_blocks * 512, 500_000)  # the room reserved beyond the data is given back; half of it also fits 64 KiB blocks


class CompareTests(Base):
    """The hint on a conflict: one word group, by size and time only (no reading of the files)."""

    def pair(self, new_size, new_time, old_size, old_time):
        a, b = self.write("n.bin", b"x" * new_size), self.write("o.bin", b"x" * old_size, self.dst)
        os.utime(a, (new_time, new_time))
        os.utime(b, (old_time, old_time))
        return core.compare(str(a), str(b))

    def test_the_same_size_and_time_is_a_hint_in_its_own_kind(self):
        self.addCleanup(i18n.set_language, "en")
        i18n.set_language("en")
        self.assertEqual(self.pair(5, 1000, 5, 1000), ("Same size and time", "same"))
        self.assertEqual(self.pair(5, 1000, 5, 1001)[1], "same")  # FAT keeps the time to two seconds
        self.assertEqual(self.pair(5, 1003, 5, 1000)[1], "good")  # more than that is a difference

    def test_only_what_speaks_for_the_new_file_is_good(self):
        self.addCleanup(i18n.set_language, "en")
        i18n.set_language("en")
        self.assertEqual(self.pair(9, 2000, 5, 1000), ("Newer, larger", "good"))
        self.assertEqual(self.pair(5, 2000, 5, 1000), ("Newer", "good"))
        self.assertEqual(self.pair(9, 1000, 5, 1000), ("Larger", "good"))

    def test_anything_against_it_is_bad_even_with_something_for_it(self):
        self.addCleanup(i18n.set_language, "en")
        i18n.set_language("en")
        self.assertEqual(self.pair(5, 1000, 9, 2000), ("Older, smaller", "bad"))
        self.assertEqual(self.pair(5, 2000, 9, 1000), ("Newer, smaller", "bad"))
        self.assertEqual(self.pair(9, 1000, 5, 2000), ("Older, larger", "bad"))
        self.assertEqual(self.pair(5, 1000, 9, 1000), ("Smaller", "bad"))

    def test_the_words_follow_the_language_and_its_separator(self):
        self.addCleanup(i18n.set_language, "en")
        i18n.set_language("de")
        self.assertEqual(self.pair(9, 2000, 5, 1000), ("Neuer, größer", "good"))
        i18n.set_language("ja")
        self.assertIn("、", self.pair(9, 2000, 5, 1000)[0])


class ConflictTests(Base):
    def setUp(self):
        super().setUp()
        self.new = self.write("f.txt", b"new!")
        self.old = self.write("f.txt", b"old", base=self.dst)
        os.utime(self.old, (1, 1))  # clearly older, and not "identical"

    def test_skip(self):
        job = self.job([self.new], policy="skip")
        self.assertEqual((self.status(job), self.old.read_bytes()), ({"f.txt": "skipped"}, b"old"))

    def test_overwrite(self):
        self.job([self.new], policy="overwrite")
        self.assertEqual(self.old.read_bytes(), b"new!")

    def test_keep_both(self):
        self.job([self.new], policy="keep_both")
        self.assertEqual(self.old.read_bytes(), b"old")
        self.assertEqual((self.dst / "f (2).txt").read_bytes(), b"new!")

    def test_newer_only(self):
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"new!")
        os.utime(self.new, (1, 1))
        os.utime(self.old, (5, 5))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"new!")  # old one was newer, untouched
        os.utime(self.new, (5, 5))
        self.old.write_bytes(b"kept")
        os.utime(self.old, (5, 5))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"kept")  # the same age is not newer
        os.utime(self.new, ns=(5_999_999_999, 5_999_999_999))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"kept")  # FAT stored the copy's time 1 s earlier: still the same file
        os.utime(self.new, (8, 8))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"new!")  # 3 s newer: replaced
        self.old.write_bytes(b"kept")
        os.utime(self.old, (5, 5))
        os.utime(self.new, (7, 7))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"new!")  # exactly 2 s newer: replaced
        self.old.write_bytes(b"other size")
        os.utime(self.old, (5, 5))
        os.utime(self.new, (6, 6))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"new!")  # within 2 s but another size: not the same file, replaced (as rsync -u)
        self.old.write_bytes(b"appended later")
        os.utime(self.old, (7, 7))
        os.utime(self.new, (6, 6))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"appended later")  # the target is the newer one, by under 2 s: an append is never undone
        os.utime(self.old, (9, 9))
        self.job([self.new], policy="newer")
        self.assertEqual(self.old.read_bytes(), b"appended later")  # 3 s newer and another size: kept as well

    def test_filesystem_type_from_the_mount_table(self):
        table = self.src / "mountinfo"
        table.write_text(
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
            "2 1 8:2 / /home rw - btrfs /dev/sda2 rw\n"
            "3 1 8:17 / /media/u/STICK rw,nosuid - vfat /dev/sdb1 rw\n"
            "4 1 8:33 / /media/u/My\\040Card rw shared:5 - exfat /dev/sdc1 rw\n"
            "5 2 0:50 / /home/u/phone rw - fuse.sshfs host: rw\n"
            "6 1 0:60 / /media/u/STICK rw - ext4 /dev/sdd1 rw\n"  # mounted later over the stick: hides it
            "7 1 8:49 / /media/u/STICKY rw - ntfs3 /dev/sde1 rw\n")
        kind = lambda path: core.fs_type(path, table)
        self.assertEqual(kind("/etc/fstab"), "ext4")
        self.assertEqual(kind("/home/u/a.txt"), "btrfs")
        self.assertEqual(kind("/home/u/phone/DCIM/a.jpg"), "fuse.sshfs")  # the deepest mount wins
        self.assertEqual(kind("/media/u/My Card/a.jpg"), "exfat")  # \040 is a space
        self.assertEqual(kind("/media/u/STICK/a.jpg"), "ext4")  # the later of two mounts on one place
        self.assertEqual(kind("/media/u/STICKY/a.jpg"), "ntfs3")  # STICK is not a prefix of STICKY
        self.assertIsNone(core.fs_type("/", self.src / "missing"))

    def test_precise_times_only_where_every_side_is_known_to_keep_them(self):
        kinds = {"/a": "ext4", "/b": "btrfs", "/c": "vfat", "/d": None}
        with mock.patch.object(core, "fs_type", side_effect=kinds.get), mock.patch("os.path.realpath", side_effect=lambda p: p):
            self.assertTrue(core.precise_times("/a", "/b"))
            self.assertFalse(core.precise_times("/a", "/c"))  # copying to a stick
            self.assertFalse(core.precise_times("/c", "/a"))  # and back from it: the source time is rounded already
            self.assertFalse(core.precise_times("/a", "/d"))  # unknown counts as imprecise

    def test_precise_times_follows_the_folder_but_not_the_file(self):
        stick = self.dst / "stick"
        stick.mkdir()
        (self.src / "to-stick").symlink_to(stick)
        (self.dst / "link.txt").symlink_to(stick / "real.txt")
        seen = []
        with mock.patch.object(core, "fs_type", side_effect=lambda p: seen.append(p) or "ext4"):
            core.precise_times(str(self.src / "to-stick" / "a.txt"), str(self.dst / "link.txt"))
        self.assertEqual(seen, [os.path.join(os.path.realpath(stick), "a.txt"), os.path.join(os.path.realpath(self.dst), "link.txt")])

    def test_identical_file_is_asked_about_too(self):
        self.job([self.new], policy="overwrite")  # copystat makes mtime equal
        ask = mock.Mock(return_value=("skip", False))
        job = self.job([self.new], ask=ask)
        ask.assert_called_once()
        self.assertEqual(self.status(job), {"f.txt": "skipped"})

    def test_ask_with_apply_to_all(self):
        self.write("g.txt", b"new-g")
        os.utime(self.write("g.txt", b"old-g", base=self.dst), (1, 1))
        ask = mock.Mock(return_value=("skip", True))
        job = self.job([self.new, self.src / "g.txt"], ask=ask, workers=1)
        ask.assert_called_once()
        self.assertEqual(set(self.status(job).values()), {"skipped"})

    def test_cancel_asks_no_further_question(self):
        for n in range(3):
            self.write(f"h{n}.txt", b"new")
            self.write(f"h{n}.txt", b"old", base=self.dst)
        calls = []

        def ask(s, d):
            calls.append(s)
            time.sleep(0.2)  # the other workers queue up behind this dialog
            return "cancel", False

        job = self.job([self.src / f"h{n}.txt" for n in range(3)], ask=ask, workers=3)
        self.assertEqual(len(calls), 1)
        self.assertTrue(job.cancelled)

    def test_cancel_from_dialog(self):
        job = self.job([self.new], ask=lambda s, d: ("cancel", False))
        self.assertTrue(job.cancelled)
        self.assertEqual(self.old.read_bytes(), b"old")


class SpeedStats(Base):
    def test_clock_counts_overlapping_threads_once(self):
        clock = core.Clock()

        def work():
            with clock:
                time.sleep(0.1)

        threads = [threading.Thread(target=work) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertAlmostEqual(clock.secs, 0.1, delta=0.07)  # not 0.3

    def test_bytes_written_and_read_back(self):
        self.write("a", b"12345")
        self.write("b", b"123")
        job = self.job([self.src / "a", self.src / "b"])
        self.assertEqual((job.written, job.readback), (8, 8))
        self.assertGreater(job.writing.secs, 0)
        self.assertGreater(job.reading.secs, 0)


class MoveTests(Base):
    def test_move_on_same_filesystem(self):
        self.write("d/a.txt", b"a")
        self.write("d/sub/b.txt", b"b")
        job = self.job([self.src / "d"], move=True)
        self.assertEqual((self.dst / "d/sub/b.txt").read_bytes(), b"b")
        self.assertFalse((self.src / "d").exists())
        self.assertEqual((job.failed, job.written), (0, 0))  # a rename writes no data

    def test_a_move_that_cannot_rename_for_another_reason_than_the_filesystem_fails_and_keeps_the_source(self):
        real = core.rename

        def refuse(a, b, replace):
            if a.endswith(core.PART):  # a copy would get its name
                return real(a, b, replace)
            raise PermissionError(errno.EACCES, "Permission denied")

        with mock.patch.object(core, "rename", refuse):
            job = self.job([self.write("a", b"x")], move=True, workers=1)  # copying instead would be a silent change of method
        self.assertEqual(self.status(job), {"a": "failed"})
        self.assertTrue((self.src / "a").exists() and not (self.dst / "a").exists())

    def test_move_across_filesystems_copies_verifies_then_deletes(self):
        f = self.write("f.txt", b"payload")
        with CrossDevice():
            job = self.job([f], move=True)
        self.assertEqual(self.status(job), {"f.txt": "verified"})
        self.assertEqual((self.dst / "f.txt").read_bytes(), b"payload")
        self.assertFalse(f.exists())

    def test_move_without_verification_flushes_the_copy_before_the_source_goes(self):
        f = self.write("f.txt", b"payload")
        with CrossDevice(), mock.patch.object(core.os, "fdatasync") as flush, \
                mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):  # a reflink needs no flush
            self.job([f], move=True, verify=False)
        self.assertTrue(flush.called)
        self.assertFalse(f.exists())

    def test_only_verifying_and_moving_wait_for_the_disk_while_copying(self):
        f = self.write("big", os.urandom(5 << 20))
        for kw in ({"verify": False}, {"verify": True}):
            events = []
            with mock.patch.object(core.os, "fdatasync", side_effect=lambda fd: events.append("sync")), mock.patch.object(core.os, "fsync"), \
                    mock.patch.object(core.Job, "_written", lambda job, n: events.append(n)):
                self.job([f], policy="overwrite", **kw)
            self.assertEqual(sum(e for e in events if e != "sync"), 5 << 20, kw)
            self.assertEqual(events.count("sync"), 2 if kw["verify"] else 0, kw)  # a speed first copy never waits while it runs

    def test_every_copy_is_flushed_once_at_the_end_and_a_disk_error_fails_it(self):
        f = self.write("big", os.urandom(2 << 20))
        with mock.patch.object(core.os, "fsync") as fsync:
            self.assertEqual(self.job([f], verify=False, policy="overwrite").results[0].status, "ok")
            fsync.assert_called_once()
        with mock.patch.object(core.os, "fsync", side_effect=OSError(errno.EIO, "disk error")):
            self.assertEqual(self.job([f], verify=False, policy="overwrite").results[0].status, "failed")
        with mock.patch.object(core.os, "fsync", side_effect=OSError(errno.EINVAL, "no flush")):
            self.assertEqual(self.job([f], verify=False, policy="overwrite").results[0].status, "ok")  # a target that cannot flush still copies
        with mock.patch.object(core.os, "fdatasync", side_effect=OSError(errno.EINVAL, "no flush")):
            result = self.job([f], verify=True, policy="overwrite").results[0]
            self.assertEqual((result.status, "Invalid" in result.error, "cannot confirm" in result.error), ("failed", False, True))  # a flush that verifying needs

    def test_a_move_to_a_target_that_cannot_flush_keeps_the_source_and_says_why(self):
        f = self.write("f", b"x" * 1000)
        with CrossDevice(), mock.patch.object(core.os, "fdatasync", side_effect=OSError(errno.ENOSYS, "no flush")), \
                mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):
            result = self.job([f], move=True, verify=False).results[0]
        self.assertEqual((result.status, "cannot confirm" in result.error, f.exists()), ("failed", True, True))

    def test_verifying_and_moving_flush_a_file_once_not_twice(self):
        for kw in ({"verify": True}, {"verify": False, "move": True}):
            with self.subTest(kw=kw), CrossDevice(), mock.patch.object(core.os, "fdatasync") as data, mock.patch.object(core, "_sync_dir"), \
                    mock.patch.object(core.os, "fsync") as whole, mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):
                self.job([self.write("small", b"x" * 1000)], policy="overwrite", **kw)
            self.assertEqual((data.call_count, whole.call_count), (1, 0), kw)

    def test_a_write_error_while_flushing_fails_the_file(self):
        f = self.write("big", os.urandom(2 << 20))
        with mock.patch.object(core.os, "fdatasync", side_effect=OSError(errno.EIO, "disk error")):
            self.assertEqual(self.job([f], verify=True, policy="overwrite").results[0].status, "failed")

    def test_a_link_on_a_filesystem_without_links_says_so(self):
        link = self.src / "l"
        link.symlink_to("nowhere")
        for code in (errno.EPERM, errno.EOPNOTSUPP):
            with self.subTest(code=code), mock.patch.object(core.os, "symlink", side_effect=OSError(code, "x")):
                job = self.job([link], policy="overwrite")
                self.assertEqual([(r.status, r.error) for r in job.results], [("failed", "The target file system cannot store links")])
        with mock.patch.object(core.os, "symlink", side_effect=OSError(errno.EACCES, "Permission denied")):
            self.assertEqual(self.job([link], policy="overwrite").results[0].error, "Permission denied")  # any other reason stays as the system says it

    def test_a_name_the_target_does_not_allow_says_so(self):
        text = "The target file system does not allow these characters in names: "
        real_mkdir, real_rename = os.mkdir, core.rename

        def refusing(real, at):  # as FAT and exFAT do
            def call(*args, **kw):
                if str(args[at]).startswith(str(self.dst)) and set(os.path.basename(args[at])) & set(':?\n'):
                    raise OSError(errno.EINVAL, "Invalid argument")
                return real(*args, **kw)
            return call

        self.write("a:b?.txt", b"x"), self.write("tab\nle", b"x"), self.write("fine", b"x"), self.write("dir:/inside", b"x")
        self.write("n" * 120 + ":", b"x")  # the temp file has only the start of the name: this one is refused at the rename, after the check
        with mock.patch.object(core.os, "mkdir", refusing(real_mkdir, 0)), mock.patch.object(core, "rename", refusing(real_rename, 1)):
            job = self.job(sorted(self.src.iterdir()))
        self.assertEqual({os.path.basename(r.src)[:8]: r.error for r in job.results},
                         {"a:b?.txt": text + "“:” “?”", "tab\nle": text + "“\\x0a”", "fine": "", "dir:": text + "“:”", "nnnnnnnn": text + "“:”"})
        self.assertClean()
        self.assertEqual(core._problem(OSError(errno.EINVAL, "Invalid argument"), "/x:y/plain"), "Invalid argument")  # another reason stays as the system says it
        self.assertEqual(core._problem(OSError(errno.EACCES, "Permission denied"), "/x/a:b"), "Permission denied")

    def test_a_move_puts_the_new_name_on_the_disk_before_the_source_goes(self):
        events, real_fsync, real_unlink = [], os.fsync, os.unlink
        dst_dir = os.path.realpath(self.dst)

        def unlink(path, *a, **kw):
            events.append(("unlink", str(path)))
            return real_unlink(path, *a, **kw)

        def fsync(fd):  # a folder may refuse with `code`, a file never here
            events.append(os.readlink(f"/proc/self/fd/{fd}"))
            if code and os.path.isdir(f"/proc/self/fd/{fd}"):
                raise OSError(code, "no")
            return real_fsync(fd)

        for verify, code, gone in ((True, 0, True), (False, 0, True), (True, errno.EINVAL, True), (True, errno.EIO, False)):
            with self.subTest(verify=verify, code=code):
                f = self.write("f.txt", b"payload")
                events.clear()
                with CrossDevice(), mock.patch.object(core.os, "fsync", fsync), mock.patch.object(core.os, "unlink", unlink), \
                        mock.patch.object(core.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "")):  # a reflink would skip the flushes
                    job = self.job([f], move=True, verify=verify, policy="overwrite")
                self.assertEqual(f.exists(), not gone)  # EINVAL: a folder that cannot be flushed; EIO: a disk error keeps the source
                self.assertEqual(job.results[0].status, ("verified" if verify else "ok") if gone else "failed")
                self.assertIn(dst_dir, events)
                if gone:
                    self.assertLess(events.index(dst_dir), events.index(("unlink", str(f))), events)

    def test_a_move_keeps_a_source_that_was_saved_after_it_was_read(self):
        class Saved(core.Job):
            def _write(self, src, part, size, verify, tick):
                digest = super()._write(src, part, size, verify, tick)
                Path(src).write_bytes(b"version 2, saved by an editor meanwhile")
                return digest

        for verify in (True, False):  # checked in phase 2, maybe hours later; unchecked right after the copy
            with self.subTest(verify=verify):
                f = self.write("doc.txt", b"version 1")
                with CrossDevice():
                    job = self.job([f], job_class=Saved, move=True, verify=verify, policy="overwrite")
                self.assertEqual([(r.status, r.error) for r in job.results],
                                 [("failed", "Copied, but the source was kept: it was changed after it was read")])
                self.assertEqual(f.read_bytes(), b"version 2, saved by an editor meanwhile")
                self.assertEqual((self.dst / "doc.txt").read_bytes(), b"version 1")  # the copy of what was read is in place
                self.assertClean()

    def test_a_move_keeps_a_source_whose_mtime_was_set_back(self):
        class Restored(core.Job):  # rsync -t, cp -p, touch -r: same size, same mtime, other content
            def _write(self, src, part, size, verify, tick):
                digest = super()._write(src, part, size, verify, tick)
                st = os.stat(src)
                Path(src).write_bytes(b"v2")
                os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
                return digest

        f = self.write("doc.txt", b"v1")
        with CrossDevice():
            job = self.job([f], job_class=Restored, move=True)
        self.assertEqual((job.results[0].status, f.read_bytes()), ("failed", b"v2"))

    def test_a_move_puts_new_folders_on_the_disk_before_a_source_goes(self):
        events, real = [], core._sync_dir
        self.write("t/sub/a.txt", b"a")
        with CrossDevice(), mock.patch.object(core, "_sync_dir", lambda p: (events.append(os.path.relpath(p, self.dst)), real(p))):
            job = self.job([self.src / "t"], move=True)
        self.assertEqual(job.results[0].status, "verified")
        self.assertEqual((sorted(events[:2]), events[2:]), ([".", "t"], ["t/sub"]))  # the parents of t and t/sub first, then the copy's own folder

    @unittest.skipIf(os.geteuid() == 0, "root may read any folder")
    def test_a_move_below_a_folder_we_may_not_read(self):
        a = self.write("a.txt", b"a")
        self.dst.chmod(0o333)
        self.addCleanup(self.dst.chmod, 0o755)
        with CrossDevice(), mock.patch.object(core.os, "sync") as flushed:
            job = core.Job(core.items_for([str(a)], str(self.dst / "new")), move=True)
            job.run()
        self.assertEqual((job.fatal, a.exists(), (self.dst / "new/a.txt").read_bytes(), flushed.called), ("", False, b"a", True))

    def test_an_overwrite_never_hits_a_file_that_is_still_to_be_copied(self):
        mine = self.write("b.txt", b"mine")
        theirs = self.write("b.txt", b"theirs", base=self.dst)  # a source of this job, lying where `mine` is going
        self.job([mine, theirs], policy="overwrite")
        self.assertEqual(theirs.read_bytes(), b"theirs")
        self.assertEqual(sorted(p.read_bytes() for p in self.dst.iterdir()), [b"mine", b"theirs", b"theirs"])  # nothing lost, each under its own name

    def test_skipped_files_keep_their_folder(self):
        self.write("d/keep.txt", b"new")
        os.utime(self.write("d/keep.txt", b"old", base=self.dst), (1, 1))
        self.job([self.src / "d"], move=True, policy="skip")
        self.assertTrue((self.src / "d/keep.txt").exists())


class CrossDevice:
    """Makes the plain rename of a move fail like it does between two disks."""
    def __enter__(self):
        real = core.rename

        def rename(a, b, replace):
            if a.endswith(core.PART):
                return real(a, b, replace)
            raise OSError(errno.EXDEV, "cross-device")

        self.patch = mock.patch.object(core, "rename", rename)
        return self.patch.__enter__()

    def __exit__(self, *exc):
        return self.patch.__exit__(*exc)


class TerminalTests(Base):
    """The terminal mode (cli.py): stdout is no terminal here, so no bar is drawn and the text is plain."""

    def run_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(desktop, "load_config", lambda: dict(desktop.DEFAULTS)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(desktop, "keep_awake", lambda: None):  # no real sleep lock from the tests
            return cli.run(cli.parser.parse_args(argv)), out.getvalue()

    def test_the_computer_stays_awake_during_the_copy_only(self):
        a = self.write("a.txt", b"alpha")
        calls = []
        with mock.patch.object(desktop, "keep_awake", lambda: calls.append("lock") or "handle"), \
                mock.patch.object(desktop, "let_sleep", lambda h: calls.append(("free", h))), \
                mock.patch.object(desktop, "load_config", lambda: dict(desktop.DEFAULTS)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(cli.parser.parse_args(["copy", "--to", str(self.dst), str(a)])), cli.OK)
        self.assertEqual(calls, ["lock", ("free", "handle")])

    @staticmethod
    def keep_awake_with(gio):
        with mock.patch.object(desktop, "Gio", gio):
            return desktop.keep_awake()

    def test_staying_awake_never_breaks_a_copy(self):
        self.assertIsNone(self.keep_awake_with(None))  # no PyGObject at all (a plain Python, as on the CI's first job)
        broken = mock.MagicMock()
        broken.bus_get_sync.side_effect = RuntimeError("no bus")
        self.assertIsNone(self.keep_awake_with(broken))
        desktop.let_sleep(None)  # nothing to release

    def test_copy_is_reported_and_exits_zero(self):
        a = self.write("a.txt", b"alpha")
        code, text = self.run_cli("copy", "--to", str(self.dst), str(a))
        self.assertEqual(code, cli.OK)
        self.assertEqual((self.dst / "a.txt").read_bytes(), b"alpha")
        self.assertIn("a.txt", text)
        self.assertIn(cli.TICK, text)

    def test_conflict_policy_from_the_command_line(self):
        a = self.write("a.txt", b"new")
        self.write("a.txt", b"old", self.dst)
        code, text = self.run_cli("copy", "--to", str(self.dst), "--on-conflict", "skip", str(a))
        self.assertEqual((code, (self.dst / "a.txt").read_bytes()), (cli.OK, b"old"))
        self.assertIn(cli.WARN, text)
        self.run_cli("copy", "--to", str(self.dst), "--on-conflict", "overwrite", str(a))
        self.assertEqual((self.dst / "a.txt").read_bytes(), b"new")

    def test_a_failure_is_exit_one_and_a_bad_call_is_two(self):
        code, text = self.run_cli("copy", "--to", str(self.dst), str(self.src / "missing"))
        self.assertEqual(code, cli.FAILED)
        self.assertIn(cli.CROSS, text)
        file = self.write("plain", b"x")
        self.assertEqual(self.run_cli("copy", "--to", str(file), str(file))[0], cli.USAGE)

    def test_a_checksum_file_is_written_into_the_destination(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        code, text = self.run_cli("copy", "--checksum-file", "sha256", "--to", str(self.dst), str(a), str(b))
        self.assertEqual(code, cli.OK)
        self.assertEqual(core.parse_sums("sha256", (self.dst / "SHA256SUMS").read_text()),
                         {"a.txt": hashlib.sha256(b"alpha").hexdigest(), "b.txt": hashlib.sha256(b"beta").hexdigest()})
        self.assertIn("SHA256SUMS", text)

    def test_the_setting_turns_it_on_and_no_checksum_file_turns_it_off(self):
        a = self.write("a.txt", b"alpha")
        with_setting = lambda: {**desktop.DEFAULTS, "sums": True, "sums_algo": "md5"}
        out = io.StringIO()
        with mock.patch.object(desktop, "load_config", with_setting), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(desktop, "keep_awake", lambda: None):
            cli.run(cli.parser.parse_args(["copy", "--to", str(self.dst), str(a)]))
            self.assertEqual(sorted(p.name for p in self.dst.iterdir()), ["a.txt", "a.txt.md5"])  # one item: named after it
            (self.dst / "a.txt.md5").unlink()
            cli.run(cli.parser.parse_args(["copy", "--no-checksum-file", "--on-conflict", "overwrite", "--to", str(self.dst), str(a)]))
        self.assertEqual(sorted(p.name for p in self.dst.iterdir()), ["a.txt"])

    def test_a_checksum_file_in_the_way_follows_the_conflict_rule(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        old_text = f"{'0' * 64}  elsewhere.txt\n"
        for rule, expected in (("skip", {"SHA256SUMS"}), ("keep_both", {"SHA256SUMS", "SHA256SUMS (2)"}), ("overwrite", {"SHA256SUMS"}), ("newer", {"SHA256SUMS"}), ("ask", {"SHA256SUMS", "SHA256SUMS (2)"})):
            with self.subTest(rule):
                for f in self.dst.iterdir():
                    f.unlink()
                (self.dst / "SHA256SUMS").write_text(old_text)
                self.run_cli("copy", "--checksum-file", "sha256", "--on-conflict", rule, "--to", str(self.dst), str(a), str(b))
                names = {p.name for p in self.dst.iterdir() if p.name.startswith("SHA256SUMS")}
                self.assertEqual(names, expected)
                kept = core.parse_sums("sha256", (self.dst / "SHA256SUMS").read_text())
                self.assertEqual(sorted(kept), {"skip": ["elsewhere.txt"], "keep_both": ["elsewhere.txt"], "overwrite": ["a.txt", "b.txt"],
                                                "newer": ["a.txt", "b.txt", "elsewhere.txt"], "ask": ["elsewhere.txt"]}[rule])  # newer = update: theirs stay, ours are added

    def test_a_move_that_only_renames_still_gets_its_checksums(self):
        a = self.write("a.txt", b"alpha")
        self.dst.joinpath("sub").mkdir()
        code, text = self.run_cli("move", "--checksum-file", "sha256", "--to", str(self.dst / "sub"), str(a))
        self.assertEqual(code, cli.OK)
        self.assertEqual(core.parse_sums("sha256", (self.dst / "sub" / "a.txt.sha256").read_text()), {"a.txt": hashlib.sha256(b"alpha").hexdigest()})

    def test_a_skipped_question_is_no_success(self):
        a = self.write("a.txt", b"new")
        self.write("a.txt", b"old", self.dst)
        code, text = self.run_cli("copy", "--to", str(self.dst), str(a))  # the rule is "ask", and there is no terminal
        self.assertEqual((code, (self.dst / "a.txt").read_bytes(), "--on-conflict" in text), (cli.FAILED, b"old", True))

    def test_an_incomplete_checksum_file_is_exit_one(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        real = core.Job._sum_of

        def unreadable(job, path):
            if path.endswith("b.txt"):
                raise OSError(errno.EIO, "disk error")
            return real(job, path)
        with mock.patch.object(core.Job, "_sum_of", unreadable):
            code, text = self.run_cli("move", "--checksum-file", "sha256", "--to", str(self.dst), str(a), str(b))
        self.assertEqual((code, list(core.parse_sums("sha256", (self.dst / "SHA256SUMS").read_text()))), (cli.FAILED, ["a.txt"]))
        self.assertIn("1 file could not be read", text)

    def test_ctrl_c_is_never_missed_while_a_job_runs(self):
        real = threading.Thread.is_alive

        def between_two_lines(thread):
            signal.raise_signal(signal.SIGINT)
            return real(thread)
        before = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        signal.signal(signal.SIGINT, signal.default_int_handler)  # it is ignored when the tests run in the background of a script
        with mock.patch.object(core.Job, "run", lambda job: job._cancel.wait(5)), mock.patch.object(threading.Thread, "is_alive", between_two_lines):
            code, text = self.run_cli("copy", "--to", str(self.dst), str(self.write("a.txt", b"alpha")))
        self.assertEqual((code, "Cancelled" in text), (cli.FAILED, True))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_ctrl_c_in_the_last_moment_still_cancels_but_never_a_background_job(self):
        real = core.Job.run

        def run(job):
            real(job)
            signal.raise_signal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        a = self.write("a.txt", b"alpha")
        for handler, code, sums in ((signal.default_int_handler, cli.FAILED, 0), (signal.SIG_IGN, cli.OK, 1)):  # a script starts "trustcopy &" with it ignored
            signal.signal(signal.SIGINT, handler)
            with mock.patch.object(core.Job, "run", run):
                self.assertEqual(self.run_cli("copy", "--on-conflict", "overwrite", "--checksum-file", "sha256", "--to", str(self.dst), str(a))[0], code)
            self.assertEqual((len(os.listdir(self.dst)) - 1, signal.getsignal(signal.SIGINT)), (sums, handler))

    def test_the_bar_never_waits_for_a_question(self):
        screen = cli.Screen(mock.Mock(total=1, step_fraction=0.5, moved=1, phase="copy", current="a.txt"), False)
        screen.on = True
        with contextlib.redirect_stderr(io.StringIO()) as out:
            with screen.lock:  # a question is open
                drawing = threading.Thread(target=screen.draw, daemon=True)
                drawing.start()
                drawing.join(2)
                self.assertEqual((drawing.is_alive(), out.getvalue()), (False, ""))
            screen.draw()
            self.assertIn("50%", out.getvalue())

    def test_ctrl_c_while_checksums_are_read_ends_cleanly(self):
        a = self.write("a.txt", b"alpha")
        with mock.patch.object(core.Job, "sum_entries", side_effect=KeyboardInterrupt):
            code, text = self.run_cli("move", "--checksum-file", "sha256", "--to", str(self.dst), str(a))
        self.assertEqual((code, "Cancelled" in text), (cli.FAILED, True))

    def test_quiet_leaves_out_the_files_that_are_fine(self):
        a = self.write("a.txt", b"alpha")
        code, text = self.run_cli("copy", "-q", "--to", str(self.dst), str(a))
        self.assertEqual(code, cli.OK)
        self.assertNotIn("a.txt", text)


class ProgramTests(Base):
    """The program as a script or a terminal starts it: a process of its own, in a home of its own."""

    def setUp(self):
        super().setUp()
        home = self.src.parent / "home"
        home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_") and k not in ("DISPLAY", "WAYLAND_DISPLAY")} | {
            "HOME": str(home), "LANGUAGE": "en", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent", "PYTHONDONTWRITEBYTECODE": "1"}

    def command(self, *argv):
        return [sys.executable, str(SRC / "trustcopy.py"), *map(str, argv)]

    def test_a_script_gets_the_exit_code(self):
        a = self.write("a.txt", b"alpha")
        done = subprocess.run(self.command("copy", "--to", self.dst, a), env=self.env, capture_output=True, text=True)
        self.assertEqual((done.returncode, (self.dst / "a.txt").read_bytes()), (0, b"alpha"), done.stderr)
        done = subprocess.run(self.command("copy", "--to", self.dst, self.src / "missing"), env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_a_closed_standard_input_is_no_terminal(self):
        a = self.write("a.txt", b"new")
        self.write("a.txt", b"old", self.dst)
        done = subprocess.run(["sh", "-c", 'exec "$@" <&-', "sh", *self.command("copy", "--to", self.dst, a)], env=self.env, capture_output=True, text=True)
        self.assertEqual((done.returncode, "--on-conflict" in done.stdout), (1, True), done.stdout + done.stderr)
        self.write("b.txt" + core.PART, b"left over", self.dst)
        for closed, code, argv in (("2>&-", 0, ("copy", "--on-conflict", "overwrite", "--to", self.dst, a)), ("<&-", 1, ("clean", self.dst)), ("<&-", 2, ("copy", "--stdin", "--to", self.dst))):
            done = subprocess.run(["sh", "-c", f'exec "$@" {closed}', "sh", *self.command(*argv)], env=self.env, capture_output=True, text=True)
            self.assertEqual((done.returncode, "Traceback" in done.stderr), (code, False), done.stdout + done.stderr)

    def test_files_from_standard_input_have_no_limit(self):
        self.write("a b.txt", b"alpha")
        uris = [(self.src / "a b.txt").as_uri(), *((self.src / f"{'x' * 80}{n}").as_uri() for n in range(30_000))]  # far beyond a command line
        done = subprocess.run(self.command("copy", "--stdin", "-q", "--to", self.dst), input="\n".join(uris), env=self.env, capture_output=True, text=True)
        self.assertEqual((done.returncode, (self.dst / "a b.txt").read_bytes(), done.stdout.count("Not found")), (1, b"alpha", 30_000))

    def test_without_a_display_a_window_is_an_error(self):
        done = subprocess.run(self.command("copy", self.write("a.txt", b"alpha")), env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertRegex(done.stderr, "no display|needs GTK 4")

    def test_ctrl_c_at_the_question_cancels(self):
        a = self.write("a.txt", b"new")
        self.write("a.txt", b"old", self.dst)
        own_terminal = "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])"  # Ctrl+C is the terminal's
        for keys, code, content in ((b"\x03", 1, b"old"), (b"o\n", 0, b"new")):
            tty, inside = os.openpty()
            with subprocess.Popen([sys.executable, "-c", own_terminal, *self.command("copy", "--to", self.dst, a)], env=self.env,
                                  stdin=inside, stdout=inside, stderr=inside, start_new_session=True) as program:
                watchdog = threading.Timer(10, program.kill)  # a program that ignores the key ends with -9
                watchdog.start()
                os.close(inside)
                text = b""
                while b"      > " not in text:
                    text += os.read(tty, 65536)  # raises when the program ends without a question
                os.write(tty, keys)
                while self.drain(tty):
                    pass
                self.assertEqual((program.wait(), (self.dst / "a.txt").read_bytes()), (code, content), text.decode(errors="replace"))
                watchdog.cancel()

    @staticmethod
    def drain(tty):
        try:
            return os.read(tty, 65536)
        except OSError:  # EIO: the program has ended
            os.close(tty)
            return b""


class HashSpeedTests(unittest.TestCase):
    def test_every_algorithm_of_both_lists_gets_a_speed(self):
        speeds = core.hash_speeds(0.01)
        self.assertEqual(set(speeds), set(core.ALGOS) | set(core.SUM_ALGOS))
        self.assertTrue(all(v > 0 for v in speeds.values()))

    def test_advice_is_the_fastest_secure_one_and_names_a_faster_weak_one(self):
        speeds = {"crc32": 3000, "sha256": 1100, "sha512": 500, "sha1": 1200, "md5": 500}
        self.assertEqual(core.speed_advice(speeds), ("sha256", "crc32"))
        self.assertEqual(core.speed_advice({**speeds, "crc32": 900, "sha1": 800}), ("sha256", None))  # nothing weak beats it: no remark
        self.assertEqual(core.speed_advice({**speeds, "sha256": 300}), ("sha512", "crc32"))
        self.assertEqual(core.speed_advice({**speeds, "sha256": 300, "sha512": 200, "crc32": 600}), ("sha256", "sha1"))  # sha1 is still the fastest overall


class SumsFileTests(Base):
    """The checksum file: hashed while the files are written, listed by what the job really copied, read later for what it did not hash."""

    def sums(self, algo, sources, **kw):
        job = self.job(sources, sums=algo, **kw)
        return job, job.sum_entries(False)

    def test_each_algorithm_gives_the_checksums_of_the_files(self):
        a = self.write("a.txt", b"alpha")
        self.write("sub/b.bin", b"beta" * 1000)
        for algo, make in (("sha256", hashlib.sha256), ("sha512", hashlib.sha512), ("sha1", lambda data: hashlib.sha1(data, usedforsecurity=False)), ("md5", lambda data: hashlib.md5(data, usedforsecurity=False))):
            with self.subTest(algo):
                job, entries = self.sums(algo, [a, self.src / "sub"], policy="overwrite")
                self.assertEqual(entries, {"a.txt": make(b"alpha").hexdigest(), "sub/b.bin": make(b"beta" * 1000).hexdigest()})
                self.assertEqual(job.sum_gap(), ([], 0))
        job, entries = self.sums("crc32", [a], policy="overwrite")
        self.assertEqual(entries, {"a.txt": f"{zlib.crc32(b'alpha'):08x}"})

    def test_a_checksum_file_has_the_name_hashtally_gives_and_sha256sum_reads_it(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        job, entries = self.sums("sha256", [a])
        self.assertEqual(Path(job.sum_target()[1]).name, "a.txt.sha256")
        job, entries = self.sums("sha256", [a, b], policy="overwrite")
        path = job.write_sums(entries)
        self.assertEqual(Path(path).name, "SHA256SUMS")
        self.assertEqual(Path(path).read_text(), f"{hashlib.sha256(b'alpha').hexdigest()}  a.txt\n{hashlib.sha256(b'beta').hexdigest()}  b.txt\n")
        if shutil.which("sha256sum"):
            self.assertEqual(subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=self.dst, capture_output=True).returncode, 0)
        job, entries = self.sums("sha1", [a, b], policy="overwrite")  # the fifth kind, as in HashTally
        path = job.write_sums(entries)
        self.assertEqual((Path(path).name, core.parse_sums("sha1", Path(path).read_text()) == entries), ("SHA1SUMS", True))
        if shutil.which("sha1sum"):
            self.assertEqual(subprocess.run(["sha1sum", "-c", "SHA1SUMS"], cwd=self.dst, capture_output=True).returncode, 0)
        job, entries = self.sums("crc32", [a, b], policy="overwrite")
        self.assertEqual(Path(job.write_sums(entries)).name, "checksums.sfv")
        self.assertClean()

    def test_without_verification_the_files_are_still_hashed_and_not_cloned(self):
        a = self.write("a.txt", b"alpha")
        with mock.patch.object(core.fcntl, "ioctl", side_effect=AssertionError("a reflink cannot be hashed")):
            job, entries = self.sums("sha256", [a], verify=False)
        self.assertEqual(entries, {"a.txt": hashlib.sha256(b"alpha").hexdigest()})

    def test_only_the_files_the_job_copied_are_listed(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        self.write("a.txt", b"alpha", self.dst)  # identical: skipped
        job, entries = self.sums("sha256", [a, b], ask=mock.Mock(return_value=("skip", False)))
        self.assertEqual((self.status(job), list(entries)), ({"a.txt": "skipped", "b.txt": "verified"}, ["b.txt"]))

    def test_switched_on_meanwhile_the_earlier_files_are_a_gap_that_can_be_read(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta" * 5000)

        class Late(core.Job):
            def _run_item(self, *args):
                super()._run_item(*args)
                self.sums = "sha256"  # ticked in the window after the first file

        job = self.job([a, b], job_class=Late, workers=1)
        gap, size = job.sum_gap()
        self.assertEqual(([Path(r.src).name for r in gap], size), (["a.txt"], 5))
        self.assertEqual(list(job.sum_entries(False)), ["b.txt"])
        entries = job.sum_entries(True)
        self.assertEqual(entries, {"a.txt": hashlib.sha256(b"alpha").hexdigest(), "b.txt": hashlib.sha256(b"beta" * 5000).hexdigest()})
        self.assertEqual(job.sum_read, 5)  # only the gap was read

    def test_a_rename_has_no_checksum_until_it_is_read(self):
        a = self.write("a.txt", b"alpha")
        job = core.Job(core.items_for([str(a)], str(self.src / "moved")), move=True, sums="sha256")
        (self.src / "moved").mkdir()
        job.run()
        self.assertEqual(self.status(job), {"a.txt": "ok"})  # renamed on one filesystem: nothing was read
        self.assertEqual((len(job.sum_gap()[0]), job.sum_entries(False)), (1, {}))
        self.assertEqual(job.sum_entries(True), {"a.txt": hashlib.sha256(b"alpha").hexdigest()})

    def test_a_file_that_is_in_the_way_is_updated_kept_beside_or_overwritten(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        old = self.dst / "SHA256SUMS"
        old_text = f"{'0' * 64}  a.txt\n{'1' * 64}  elsewhere/c.txt\n"
        job, entries = self.sums("sha256", [a, b], policy="overwrite")
        old.write_text(old_text)
        path, found, _mtime = job.sum_existing()
        self.assertEqual((path, found), (str(old), {"a.txt": "0" * 64, "elsewhere/c.txt": "1" * 64}))
        job.write_sums(entries, "update")  # this job's files replace theirs, the others stay
        self.assertEqual(core.parse_sums("sha256", old.read_text()), {"a.txt": entries["a.txt"], "elsewhere/c.txt": "1" * 64, "b.txt": entries["b.txt"]})
        old.write_text(old_text)
        self.assertEqual(Path(job.write_sums(entries, "keep_both")).name, "SHA256SUMS (2)")
        self.assertEqual(old.read_text(), old_text)
        job.write_sums(entries, "overwrite")
        self.assertEqual(core.parse_sums("sha256", old.read_text()), entries)
        self.assertClean()

    def test_an_update_keeps_what_it_cannot_read_and_never_touches_a_file_of_the_job(self):
        a, b = self.write("a.txt", b"alpha"), self.write("b.txt", b"beta")
        job, entries = self.sums("sha256", [a, b], policy="overwrite")
        old = self.dst / "SHA256SUMS"
        # a name that is no UTF-8 stays byte for byte, one with a carriage return or a form feed stays one entry
        old.write_bytes(b"1" * 64 + b"  caf\xe9.txt\n" + b"\\" + b"2" * 64 + b"  a\\rb\n" + b"3" * 64 + b"  x\x0cy\r\n")
        job.write_sums(entries, "update")
        kept = old.read_bytes()
        self.assertIn(b"  caf\xe9.txt\n", kept)
        self.assertEqual(core.parse_sums("sha256", kept.decode("utf-8", "surrogateescape")),
                         {"caf\udce9.txt": "1" * 64, "a\rb": "2" * 64, "x\x0cy": "3" * 64, **entries})
        # a line that is no entry (BSD style): a file of its own, the old one is untouched
        bsd = f"SHA256 (tagged.iso) = {'4' * 64}\n"
        old.write_text(bsd)
        self.assertEqual(Path(job.write_sums(entries, "update")).name, "SHA256SUMS (2)")
        self.assertEqual(old.read_text(), bsd)
        # a file of someone else with the ending of a temp file is left alone
        victim = self.src / "victim"
        victim.write_text("IMPORTANT")
        os.symlink(victim, str(self.dst / "SHA256SUMS") + core.PART)
        job.write_sums(entries, "overwrite")
        self.assertEqual((victim.read_text(), len(list(self.dst.glob("*" + core.PART)))), ("IMPORTANT", 1))
        with mock.patch.object(core.os, "replace", side_effect=OSError(errno.EIO, "disk error")), self.assertRaises(OSError):
            job.write_sums(entries, "overwrite")
        self.assertEqual(len(list(self.dst.glob("*" + core.PART))), 1)  # a failure leaves no temp file
        # the job copied a file with the name of the checksum file: it is not replaced, whatever the policy
        self.write("SHA256SUMS", b"the user's own list")
        job, entries = self.sums("sha256", [a, self.src / "SHA256SUMS"], policy="overwrite")
        for how in ("overwrite", "update"):
            self.assertNotEqual(Path(job.write_sums(entries, how)).name, "SHA256SUMS")
            self.assertEqual((self.dst / "SHA256SUMS").read_bytes(), b"the user's own list")

    def test_names_with_odd_characters_survive_the_round_trip(self):
        entries = {"a b/c  d.txt": "a" * 64, "back\\slash.txt": "b" * 64, "new\nline.txt": "c" * 64, "ü/ß.txt": "d" * 64}
        self.assertEqual(core.parse_sums("sha256", core.format_sums("sha256", entries)), entries)
        crc = {"a b/c  d.txt": "deadbeef", "ü.txt": "00000001"}
        self.assertEqual(core.parse_sums("crc32", core.format_sums("crc32", crc)), crc)
        self.assertEqual(core.parse_sums("sha256", f"# a comment\n\n; another\nnot a line\n{'e' * 64} *bin.dat\n"), {"bin.dat": "e" * 64})

    def test_an_sfv_refuses_the_names_it_cannot_hold(self):
        for name in (";a", " #a", "a\nb", "end ", " "):
            with self.subTest(name=name), self.assertRaisesRegex(OSError, "SFV"):
                core.refuse_sfv_names("crc32", ["fine", name])
        fine = {name: "deadbeef" for name in ("a", "a;b", " a", "a  b", "a\\b", "a\rb")}
        core.refuse_sfv_names("crc32", fine)
        self.assertEqual(core.parse_sums("crc32", core.format_sums("crc32", fine)), fine)
        core.refuse_sfv_names("sha256", [";a", "a\nb"])  # the others have an escape for them
        job, entries = self.sums("crc32", [self.write("#a", b"x")])
        with self.assertRaisesRegex(OSError, "SFV"):
            job.write_sums(entries)
        self.assertEqual([p.name for p in self.dst.iterdir()], ["#a"])

    def test_an_update_replaces_the_entry_in_its_other_spelling(self):
        a, b = self.write("a.txt", b"new"), self.write("b.txt", b"b")
        (self.dst / "SHA256SUMS").write_text(f"{'0' * 64}  ./a.txt\n{'1' * 64}  ./other.txt\n")
        job, entries = self.sums("sha256", [a, b])
        text = Path(job.write_sums(entries, "update")).read_text()
        self.assertEqual(core.parse_sums("sha256", text), {**entries, "./other.txt": "1" * 64})  # a line of another file stays as it was written

    def test_a_file_that_cannot_be_read_is_named(self):
        a, b = self.write("a.txt", b"a"), self.write("b.txt", b"b")
        job = self.job([a, b], sums="sha256", move=True)  # only renamed: read afterwards
        real = core.Job._sum_of
        with mock.patch.object(core.Job, "_sum_of", lambda job, path: real(job, path) if path.endswith("a.txt") else (_ for _ in ()).throw(OSError(errno.EIO, "disk error"))):
            self.assertEqual((list(job.sum_entries(True)), job.sum_missed), (["a.txt"], ["b.txt"]))

    def test_a_cancel_ends_the_reading_of_checksums(self):
        job = self.job([self.write("a.txt", b"a")], sums="sha256", move=True)
        job.cancel()
        with self.assertRaises(core.Cancelled):
            job.sum_entries(True)


class SparseTests(Base):
    """A sparse file (holes: a VM disk, a preallocated download) stays sparse on the target."""
    SIZE = 64 << 20

    def make(self, name="s.img", holes_only=False):
        p = self.src / name
        with open(p, "wb") as f:
            f.truncate(self.SIZE)
            if not holes_only:
                f.seek(10 << 20)
                f.write(b"A" * 5000)
                f.seek(40 << 20)
                f.write(b"B" * 70000)  # and a hole to the end
        if p.stat().st_blocks * 512 > self.SIZE // 2:
            self.skipTest("this filesystem does not keep holes")
        return p

    @staticmethod
    def sha(p):
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()

    def test_the_extents_are_the_parts_with_data(self):
        with open(self.make(), "rb") as f:
            extents, size = core._data_extents(f.fileno())
        self.assertEqual(size, self.SIZE)
        self.assertEqual(sum(length for _o, length in extents) < 1 << 20, True)
        self.assertTrue(any(o <= 10 << 20 < o + length for o, length in extents) and any(o <= 40 << 20 < o + length for o, length in extents))
        plain = self.write("plain.bin", b"x" * (3 << 20))
        with open(plain, "rb") as f:
            self.assertIsNone(core._data_extents(f.fileno()))  # no hole: an ordinary file

    def test_holes_stay_holes_and_the_content_is_the_same(self):
        src = self.make()
        for verify in (True, False):
            with self.subTest(verify=verify):
                job = self.job([src], verify=verify, policy="overwrite")
                dst = self.dst / "s.img"
                self.assertEqual(job.results[0].status, "verified" if verify else "ok")
                self.assertEqual(dst.stat().st_size, self.SIZE)
                self.assertLess(dst.stat().st_blocks * 512, 2 << 20)  # a full copy takes the 64 MiB
                self.assertEqual(self.sha(dst), self.sha(src))
                self.assertLess(job.written, 1 << 20)  # only the data was written
                self.assertLess(job.readback, 1 << 20)  # and only the data was read back: a hole is hashed as zeros, not read, and is no read speed
                self.assertEqual(job.done, job.total)  # the holes count as done, so the bar ends at 100%
                self.assertClean()

    def test_a_source_that_shrank_gets_no_zeros_at_the_end(self):
        src = self.src / "shrunk.img"
        src.write_bytes(b"x" * (1 << 20))  # the parts were found when it was bigger: 2 MiB of data and a size of 9 MiB
        with mock.patch.object(core, "_data_extents", return_value=([(0, 2 << 20)], 9 << 20)):
            job = self.job([src], verify=False)
        self.assertEqual((job.results[0].status, (self.dst / "shrunk.img").stat().st_size), ("ok", 1 << 20))

    def test_a_file_that_is_only_a_hole_is_a_hole_of_its_size(self):
        src = self.make("empty.img", holes_only=True)
        job = self.job([src])
        dst = self.dst / "empty.img"
        self.assertEqual((job.results[0].status, dst.stat().st_size, dst.stat().st_blocks), ("verified", self.SIZE, 0))
        self.assertEqual(self.sha(dst), self.sha(src))

    def test_the_checksum_file_sees_the_holes_as_zeros(self):
        src = self.make()
        job = self.job([src], sums="sha256")
        self.assertEqual(job.sum_entries(False), {"s.img": self.sha(src)})

    def test_a_damaged_copy_of_a_sparse_file_is_still_caught(self):
        src = self.make()
        Corrupting.bad = 99  # every read-back returns wrong data, so the retries fail too
        job = self.job([src], job_class=Corrupting, policy="overwrite")
        self.assertEqual(self.status(job), {"s.img": "failed"})

    def test_the_room_check_counts_what_a_sparse_file_takes_not_its_size(self):
        sparse, plain = self.make(), self.write("plain.bin", b"x" * (3 << 20))
        scarce = types.SimpleNamespace(total=10**12, free=10 << 20)  # a target with 10 MiB free
        with mock.patch.object(core.shutil, "disk_usage", return_value=scarce):
            job = self.job([sparse], policy="overwrite")  # 64 MiB long, about 80 KB of data
            self.assertEqual((job.fatal, job.results[0].status), ("", "verified"))
            job = self.job([self.write("big.bin", b"y" * (12 << 20))], policy="overwrite")  # no holes: 12 MiB do not fit
            self.assertIn("Not enough space", job.fatal)
        self.assertEqual(plain.stat().st_size, 3 << 20)

    def test_holes_are_no_moved_bytes_in_either_step(self):
        job = self.job([self.make(holes_only=True)])
        self.assertEqual((job.results[0].status, job.written, job.readback), ("verified", 0, 0))
        self.assertEqual((job.done, job.moved), (job.total, 0))

    def test_a_move_that_has_to_copy_keeps_the_holes_and_removes_the_source(self):
        src = self.make()
        expected = self.sha(src)
        with mock.patch.object(core.Job, "_rename", return_value=None):  # as on another filesystem: no rename, a copy
            job = self.job([src], move=True, policy="overwrite")
        dst = self.dst / "s.img"
        self.assertEqual((job.results[0].status, src.exists(), dst.stat().st_size), ("verified", False, self.SIZE))
        self.assertLess(dst.stat().st_blocks * 512, 2 << 20)
        self.assertEqual(self.sha(dst), expected)


class PowerTests(unittest.TestCase):
    def test_power_asks_logind_and_reports_what_goes_wrong(self):
        bus = mock.MagicMock()
        with mock.patch.object(desktop, "Gio") as gio, mock.patch.object(desktop, "GLib"):
            gio.bus_get_sync.return_value = bus
            self.assertIsNone(desktop.power("poweroff"))
            self.assertEqual(bus.call_sync.call_args.args[3], "PowerOff")
            self.assertIsNone(desktop.power("suspend"))
            self.assertEqual(bus.call_sync.call_args.args[3], "Suspend")
            bus.call_sync.side_effect = RuntimeError("Access denied")
            self.assertEqual(desktop.power("poweroff"), "Access denied")
        with mock.patch.object(desktop, "Gio", None):
            self.assertTrue(desktop.power("poweroff"))  # no PyGObject: a text, no crash


class LeftoverTests(Base):
    def setUp(self):
        super().setUp()
        self.part = self.write("a.bin" + core.PART, b"half", self.dst)
        self.deep = self.write("sub/deeper/b.bin" + core.PART.upper(), b"123456", self.dst)  # exFAT ignores the case
        self.write("keep.txt", b"x", self.dst)
        (self.dst / "folder.trustpart").mkdir()  # a folder is never a leftover
        os.symlink("keep.txt", self.dst / "link.bin.trustpart")  # a link is, and is never followed

    def paths(self, found):
        return sorted(Path(p).relative_to(self.dst).as_posix() for p, _size in found)

    def test_a_folder_is_searched_alone_or_with_everything_below(self):
        self.assertEqual(self.paths(core.find_leftovers([str(self.dst)])), ["a.bin.trustpart", "link.bin.trustpart"])
        self.assertEqual(self.paths(core.find_leftovers([str(self.dst)], deep=True)),
                         ["a.bin.trustpart", "link.bin.trustpart", "sub/deeper/b.bin.TRUSTPART"])
        self.assertEqual(dict(core.find_leftovers([str(self.dst)]))[str(self.part)], 4)
        self.assertEqual(core.find_leftovers([str(self.dst / "missing")]), [])

    def test_removing_looks_again_and_deletes_nothing_else(self):
        found = [p for p, _size in core.find_leftovers([str(self.dst)], deep=True)]
        keep = str(self.dst / "keep.txt")
        gone, errors = core.remove_leftovers(found + [keep, str(self.dst / "folder.trustpart"), str(self.dst / "vanished.trustpart")])
        self.assertEqual((gone, sorted(Path(p).name for p, _e in errors)), (4, ["folder.trustpart", "keep.txt"]))  # the vanished one counts as gone
        self.assertEqual(core.find_leftovers([str(self.dst)], deep=True), [])
        self.assertTrue(Path(keep).exists() and (self.dst / "folder.trustpart").is_dir())

    def test_a_finished_copy_leaves_none_behind(self):
        a = self.write("c.txt", b"data")
        self.job([a])
        self.assertEqual(self.paths(core.find_leftovers([str(self.dst)], deep=True)),
                         ["a.bin.trustpart", "link.bin.trustpart", "sub/deeper/b.bin.TRUSTPART"])  # only the planted ones

    def test_another_process_sees_that_a_job_runs(self):
        look = f"import sys; sys.path.insert(0, {str(SRC)!r}); import core; print(core.job_running())"
        seen = []

        class Watch(core.Job):
            def _write(job, *args):
                seen.append(subprocess.run([sys.executable, "-c", look], capture_output=True, text=True).stdout.strip())
                return super()._write(*args)
        self.job([self.write("c.txt", b"data")], job_class=Watch)
        self.assertEqual(seen, ["True"])
        with mock.patch.object(core.fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks here")):
            self.assertIsNone(core._job_lock())  # no lock is no reason to refuse a job
            self.assertFalse(core.job_running())

    def test_an_update_of_the_program_does_not_hide_a_running_job(self):
        shutil.copytree(SRC, self.dst / "app")
        code = ("import os, core; lock = core._job_lock(); before = core.job_running()\n"
                "os.rename('core.py', 'old.py'); open('core.py', 'w').close()  # as dpkg does\n"
                "print(before, core.job_running())")
        done = subprocess.run([sys.executable, "-c", code], cwd=self.dst / "app", capture_output=True, text=True)
        self.assertEqual(done.stdout, "True True\n", done.stderr)

    def test_a_job_gets_its_lock_while_another_process_looks(self):
        looking = core.os.open(core.PROGRAM, os.O_RDONLY)
        core.fcntl.flock(looking, core.fcntl.LOCK_EX)
        threading.Timer(0.05, os.close, [looking]).start()
        lock = core._job_lock()
        self.assertIsNotNone(lock)
        os.close(lock)


class CleanCommandTests(Base):
    def run_clean(self, *argv, tty=False, answer=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys.stdin, "isatty", lambda: tty), mock.patch("builtins.input", lambda prompt="": answer):
            return cli.clean(list(argv)), out.getvalue()

    def setUp(self):
        super().setUp()
        self.part = self.write("x.bin" + core.PART, b"half", self.dst)
        patch = mock.patch.object(core, "job_running", return_value=False)  # a job of another test, or of a second test run, may still hold the lock
        self.running = patch.start()
        self.addCleanup(patch.stop)

    def test_nothing_to_clean(self):
        self.part.unlink()
        code, text = self.run_clean(str(self.dst))
        self.assertEqual((code, cli.TICK in text), (cli.OK, True))

    def test_yes_deletes_without_asking(self):
        code, text = self.run_clean("--yes", str(self.dst))
        self.assertEqual((code, self.part.exists()), (cli.OK, False))
        self.assertIn(cli.TICK, text)

    def test_without_a_terminal_it_only_lists(self):
        code, text = self.run_clean(str(self.dst))
        self.assertEqual((code, self.part.exists()), (cli.FAILED, True))
        self.assertIn("x.bin" + core.PART, text)

    def test_the_answer_decides_at_a_terminal(self):
        self.assertEqual(self.run_clean(str(self.dst), tty=True, answer="n")[0], cli.OK)
        self.assertTrue(self.part.exists())
        self.assertEqual(self.run_clean(str(self.dst), tty=True, answer="y")[0], cli.OK)
        self.assertFalse(self.part.exists())

    def test_nothing_is_deleted_while_a_job_runs(self):
        self.running.return_value = True
        self.assertEqual((self.run_clean("--yes", str(self.dst))[0], self.part.exists()), (cli.USAGE, True))

    def test_a_missing_folder_is_a_usage_error(self):
        self.assertEqual(self.run_clean(str(self.dst / "missing"))[0], cli.USAGE)


class SameNameTests(Base):
    """Two sources with one name (search results, clipboard) must keep both, however the workers interleave."""

    def pairs(self, n):
        return [self.write(f"{side}/f{i}.txt", f"{side}{i}".encode()) for i in range(n) for side in "AB"]

    def contents(self):
        return sorted(p.read_bytes().decode() for p in self.dst.iterdir())

    def test_copy_keeps_both(self):
        for workers in (1, 4):
            with self.subTest(workers=workers):
                for p in self.dst.iterdir():
                    p.unlink()
                self.job(self.pairs(30), workers=workers, verify=False)
                self.assertEqual(self.contents(), sorted(f"{side}{i}" for i in range(30) for side in "AB"))
                self.assertClean()

    def test_move_keeps_both(self):
        for workers in (1, 4):
            with self.subTest(workers=workers):
                for p in self.dst.iterdir():
                    p.unlink()
                files = self.pairs(30)
                self.job(files, move=True, workers=workers)
                self.assertEqual(len(self.contents()), 60)
                self.assertEqual([p for p in files if p.exists()], [])

    def test_overwrite_policy_never_overwrites_a_file_of_the_same_job(self):
        self.write("x.bin", b"old", base=self.dst)
        self.job([self.write("A/x.bin", b"A"), self.write("B/x.bin", b"B")], policy="overwrite", workers=1)
        self.assertEqual(self.contents(), ["A", "B"])  # the old file made way for one of them, the other was kept beside it


class CaseFoldingTargetTests(Base):
    def test_names_that_differ_only_in_case_never_share_a_target(self):
        # exFAT, NTFS and SMB targets treat them as one file: the second must get a new name, however the workers interleave
        job = core.Job([])
        first = job._resolve("/x/Readme.md", str(self.dst / "Readme.md"))
        second = job._resolve("/x/README.md", str(self.dst / "README.md"))
        self.assertEqual((first, second), (str(self.dst / "Readme.md"), str(self.dst / "README (2).md")))
        self.assertEqual(job._resolve("/x/readme.MD", str(self.dst / "readme.MD")), str(self.dst / "readme (3).MD"))


class DamagedPlanTests(Base):
    def test_a_missing_source_fails_alone(self):
        job = self.job([self.src / "gone", self.write("ok.txt", b"ok")])
        self.assertEqual((job.fatal, self.status(job)), ("", {"gone": "failed", "ok.txt": "verified"}))
        self.assertEqual((job.count, len(job.results)), (1, 2))  # "items remaining" ignores the refusal

    def test_a_folder_that_cannot_be_created_fails_without_its_content(self):
        self.write("d/sub/a.txt", b"a")
        self.write("d", b"a file in the way", base=self.dst)
        job = self.job([self.src / "d", self.write("ok.txt", b"ok")])
        self.assertEqual((job.fatal, self.status(job)), ("", {"d": "failed", "ok.txt": "verified"}))  # one line, not one per subfolder

    def test_a_source_that_is_gone_while_the_target_exists_fails_alone(self):
        self.write("gone.txt", b"already moved", base=self.dst)  # a second paste after cut + paste into the same folder
        job = self.job([self.src / "gone.txt", self.write("ok.txt", b"ok")], move=True)
        self.assertEqual((job.fatal, self.status(job)), ("", {"gone.txt": "failed", "ok.txt": "ok"}))

    def test_a_move_keeps_an_empty_folder_whose_target_cannot_be_created(self):
        (self.src / "d").mkdir()
        self.write("d", b"a file in the way", base=self.dst)
        with CrossDevice():
            job = self.job([self.src / "d"], move=True, policy="skip")
        self.assertEqual((self.status(job), (self.src / "d").is_dir()), ({"d": "failed"}, True))

    def test_a_private_folder_is_private_from_the_start(self):
        self.write("d/key", b"secret")
        (self.src / "d").chmod(0o700)
        modes = []

        class Watch(core.Job):
            def _write(job, src, part, *args):
                modes.append(stat.S_IMODE(os.stat(os.path.dirname(part)).st_mode))
                job.cancel()  # what a cancel leaves behind stays private too
                return super()._write(src, part, *args)
        self.job([self.src / "d"], job_class=Watch)
        self.assertEqual(modes, [0o700])

    def test_a_move_flushes_every_new_level_of_the_target_folder(self):
        f, flushed = self.write("f", b"x"), []
        with CrossDevice(), mock.patch.object(core, "_sync_dir", lambda path: flushed.append((path, f.exists()))):
            core.Job([(str(f), str(self.dst / "new/deeper/f"))], move=True).run()
        self.assertFalse(f.exists())
        for folder in (self.dst, self.dst / "new"):
            self.assertIn((str(folder), True), flushed)  # while the source was still there

    def test_a_copy_of_somebody_elses_program_loses_its_set_user_id(self):
        f = self.write("tool", b"x")
        f.chmod(0o6755)
        mode = lambda: stat.S_IMODE((self.dst / "tool").stat().st_mode)
        self.job([f])
        self.assertEqual(mode(), 0o6755)  # one's own: as cp -p does
        real = os.stat

        def stat_as_root(path, *args, **kw):
            st = real(path, *args, **kw)
            return types.SimpleNamespace(st_mode=st.st_mode, st_uid=0, st_gid=0) if path == str(f) else st
        with mock.patch.object(core.os, "stat", stat_as_root):
            core.Job._drop_foreign_ids(str(f), str(self.dst / "tool"))
        self.assertEqual(mode(), 0o755 if os.geteuid() else 0o6755)


class TempFileTest(Base):
    def test_a_foreign_part_file_is_neither_used_nor_deleted(self):
        victim = self.write("victim.txt", b"precious", base=self.dst.parent)
        link, other = self.dst / "a.txt.trustpart", self.write("b.txt.trustpart", b"foreign", base=self.dst)
        os.symlink(victim, link)
        job = self.job([self.write("a.txt", b"new"), self.write("b.txt", b"new")])
        self.assertEqual(self.status(job), {"a.txt": "verified", "b.txt": "verified"})
        self.assertEqual((victim.read_bytes(), link.is_symlink(), other.read_bytes()), (b"precious", True, b"foreign"))
        self.assertEqual(len(list(self.dst.iterdir())), 4)  # and no temp file of its own is left

    def test_two_jobs_on_one_target_never_share_a_temp_file(self):
        (self.dst / "f").write_bytes(b"old")
        first, second = self.write("1/f", b"A" * 5000), self.write("2/f", b"B" * 10)
        parts = []

        class Slow(core.Job):
            def _hash(self, path, tick, size=None):
                digest = super()._hash(path, tick, size)
                parts.append(path)
                if len(parts) == 1:  # between the check and the rename another process copies to the same target
                    run([second], job_class=Slow, policy="overwrite")
                return digest

        run = self.job
        self.assertEqual(self.status(run([first], job_class=Slow, policy="overwrite")), {"f": "verified"})
        self.assertEqual((len(set(parts)), (self.dst / "f").read_bytes()), (2, b"A" * 5000))  # what was checked is what has the name
        self.assertClean()

    def test_names_up_to_the_limit_of_the_filesystem_are_copied(self):
        names = ["n" * 255, "ü" * 127, "録" * 85, "x" * 99 + "ü" * 70]  # 255, 254, 255 and 239 bytes; the last is cut within a letter
        job = self.job([self.write(n, b"x") for n in names])
        self.assertEqual(self.status(job), dict.fromkeys(names, "verified"))
        self.assertClean()


class LateTargetTest(Base):
    """A file that appears at the target after the conflict check is never replaced: the new one goes beside it."""

    def test_a_yes_for_one_source_is_none_for_its_twin(self):
        """Two sources of one name: the older one arrives between the decision for the newer one and its claim, and must not use its permission."""
        target = self.dst / "f"
        target.write_bytes(b"existing")
        os.utime(target, (2000, 2000))
        items = [(str(self.write(f"{name}/f", name.encode())), str(target)) for name in ("newer", "older")]
        os.utime(items[0][0], (3000, 3000))
        os.utime(items[1][0], (1000, 1000))
        decided, resolved = threading.Event(), threading.Event()

        class Job(core.Job):
            def _decide(self, src, dst):
                if "older" in src:
                    decided.wait(5)
                answer = super()._decide(src, dst)
                if "newer" in src:
                    decided.set()
                    resolved.wait(5)
                return answer

            def _resolve(self, src, dst):
                try:
                    return super()._resolve(src, dst)
                finally:
                    if "older" in src:
                        resolved.set()

        job = Job(items, policy="newer", workers=2)
        job.run()
        self.assertEqual(target.read_bytes(), b"newer")
        self.assertEqual(sorted(r.status for r in job.results), ["skipped", "verified"])

    def test_a_name_too_long_for_the_target_fails_before_anything_is_written(self):
        name = "n" * 255
        (self.dst / name).write_bytes(b"old")
        job = self.job([self.write(name, b"new")], policy="keep_both")  # " (2)" does not fit
        self.assertEqual((job.failed, job.written), (1, 0))
        self.assertEqual([p.name for p in self.dst.iterdir()], [name])

    def test_a_checksum_file_that_appears_meanwhile_stays(self):
        job = self.job([self.write("a", b"a"), self.write("b", b"b")], sums="sha256")
        real = core.format_sums

        def slow(*args):
            (self.dst / "SHA256SUMS").write_text("foreign")
            return real(*args)

        with mock.patch.object(core, "format_sums", slow):
            path = job.write_sums(job.sum_entries(False))
        self.assertEqual((Path(path).name, (self.dst / "SHA256SUMS").read_text()), ("SHA256SUMS (2)", "foreign"))

    def appearing(self, hook):
        dst = self.dst

        class Appearing(core.Job):
            pass

        def late(job, *args):
            if not (dst / "f.txt").exists():
                (dst / "f.txt").write_bytes(b"foreign")
            return getattr(core.Job, hook)(job, *args)
        setattr(Appearing, hook, late)
        return Appearing

    def check(self, job, status="verified"):
        self.assertEqual([(Path(r.dst).name, r.status) for r in job.results], [("f (2).txt", status)])
        self.assertEqual(((self.dst / "f.txt").read_bytes(), (self.dst / "f (2).txt").read_bytes()), (b"foreign", b"new"))
        self.assertClean()

    def reset(self):
        for f in self.dst.iterdir():
            f.unlink()

    def test_a_copy_keeps_it(self):
        f = self.write("f.txt", b"new")
        for policy in ("ask", "overwrite", "newer", "skip"):  # there was no conflict to apply the rule to
            with self.subTest(policy=policy):
                self.check(self.job([f], job_class=self.appearing("_write"), policy=policy))
                self.reset()
        self.check(self.job([f], job_class=self.appearing("_write"), verify=False), "ok")

    def test_a_move_keeps_it(self):
        f = self.write("f.txt", b"new")
        self.check(self.job([f], job_class=self.appearing("_transfer"), move=True), "ok")  # a rename
        self.assertFalse(f.exists())
        self.reset()
        self.write("f.txt", b"new")
        with CrossDevice():
            self.check(self.job([f], job_class=self.appearing("_write"), move=True))
        self.assertFalse(f.exists())

    def test_a_filesystem_without_the_atomic_rename_keeps_it_too(self):
        def refuse(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        f = self.write("f.txt", b"new")
        for renameat2 in (refuse, None):
            with self.subTest(renameat2=renameat2), mock.patch.object(core, "_renameat2", renameat2):
                self.check(self.job([f], job_class=self.appearing("_write")))
                self.reset()
                self.assertEqual(self.status(self.job([f])), {"f.txt": "verified"})  # nothing in the way: the plain name
                self.reset()

    def test_a_file_the_user_agreed_to_replace_is_replaced(self):
        self.write("f.txt", b"old", base=self.dst)
        job = self.job([self.write("f.txt", b"new")], ask=lambda src, dst: ("overwrite", False))
        self.assertEqual(self.status(job), {"f.txt": "verified"})
        self.assertEqual([(p.name, p.read_bytes()) for p in self.dst.iterdir()], [("f.txt", b"new")])

    def test_the_checksum_file_lists_the_name_the_copy_got(self):
        for verify in (True, False):
            job = self.job([self.write("f.txt", b"new")], job_class=self.appearing("_write"), verify=verify, sums="sha256")
            self.assertEqual((job.sum_gap()[0], job.sum_entries(False)), ([], {"f (2).txt": hashlib.sha256(b"new").hexdigest()}))
            self.reset()


class CancelScanTest(Base):
    def test_a_cancel_stops_the_scan(self):
        for i in range(200):
            self.write(f"d/{i % 10}/{i}", b"x")
        job = core.Job(core.items_for([str(self.src / "d")], str(self.dst)))
        seen, real = [], os.lstat

        def lstat(path, *args, **kw):
            seen.append(path)
            if len(seen) == 20:
                job.cancel()
            return real(path, *args, **kw)

        with mock.patch.object(core.os, "lstat", lstat):
            job.run()
        self.assertLess(len(seen), 25)  # at most what it was busy with
        self.assertEqual((job.finished, job.cancelled, job.fatal, job.results), (True, True, "", []))
        self.assertEqual(list(self.dst.iterdir()), [])


class RetryMoveTest(Base):
    def test_a_retried_move_removes_the_folders_the_first_run_left(self):
        self.write("album/cd1/a.flac", b"a")
        b = self.write("album/cd1/b.flac", b"b")
        real_open = open

        def flaky(path, *args, **kw):
            if path == str(b):
                raise PermissionError(errno.EACCES, "denied")
            return real_open(path, *args, **kw)

        with CrossDevice(), mock.patch("builtins.open", flaky):  # a copy and delete, as between two disks
            first = self.job([self.src / "album"], move=True)
        self.assertEqual(self.status(first)["b.flac"], "failed")
        self.assertTrue(b.exists())
        retry = core.Job([(r.src, r.dst) for r in first.results if r.status == "failed"], move=True, dirs=first.dirs)
        with CrossDevice():
            retry.run()
        self.assertEqual((self.dst / "album/cd1/b.flac").read_bytes(), b"b")
        self.assertFalse((self.src / "album").exists())


class LenientTargetTest(Base):
    def test_names_a_lenient_filesystem_takes_for_one_get_two_targets(self):
        self.assertEqual(core.name_key("/t/Caf\u00e9./a"), core.name_key("/t/cafe\u0301/A"))  # case, a trailing dot, NFC against NFD
        self.assertNotEqual(core.name_key("/t/.hidden"), core.name_key("/t/hidden"))  # only a dot at the end goes
        names = ["Notizen", "Notizen.", "Caf\u00e9.flac", "Cafe\u0301.flac"]
        for n in names:
            self.write(n, n.encode())
        job = core.Job(core.items_for([str(self.src / n) for n in names], str(self.dst)), verify=False, workers=1)
        keys = {core.name_key(job._resolve(a, b)) for a, b in job.items}
        self.assertEqual(len(keys), 4)


class LeftoverPartTest(Base):
    def test_a_leftover_part_is_skipped_not_taken_for_the_temp_file_of_its_neighbour(self):
        big = os.urandom(3 << 20)
        self.write("d/big.bin", big)
        self.write("d/big.bin" + core.PART, b"leftover")
        os.symlink("big.bin", self.src / "d/big.bin.TRUSTPART")  # a link, and the case exFAT ignores
        for move in (False, True):
            with CrossDevice() if move else contextlib.nullcontext():
                job = self.job([self.src / "d"], move=move, verify=False, workers=4)
            self.assertEqual((self.dst / "d/big.bin").read_bytes(), big)
            self.assertEqual((self.status(job)["big.bin" + core.PART], self.status(job)["big.bin.TRUSTPART"]), ("skipped", "skipped"))
            self.assertFalse((self.dst / ("d/big.bin" + core.PART)).exists())
        self.assertTrue((self.src / ("d/big.bin" + core.PART)).exists())  # the move leaves it, and so its folder


class LinkToFolderTest(Base):
    def test_a_link_to_a_folder_can_be_copied_into_that_folder(self):
        self.write("Photos/a.jpg", b"x")
        os.symlink("Photos", self.src / "Photos-link")
        job = core.Job(core.items_for([str(self.src / "Photos-link")], str(self.src / "Photos")))
        job.run()
        self.assertEqual(os.readlink(self.src / "Photos/Photos-link"), "Photos")


class CancelTest(Base):
    def test_cancel_leaves_nothing_behind(self):
        started, go = threading.Event(), threading.Event()

        class Slow(core.Job):
            def _pump(self, *a):
                started.set()
                go.wait(5)
                super()._pump(*a)

        f = self.write("a/big.bin", os.urandom(6 << 20))
        job = Slow(core.items_for([str(self.src / "a")], str(self.dst)))
        t = threading.Thread(target=job.run)
        t.start()
        self.assertTrue(started.wait(5))
        self.assertEqual(len(list(self.dst.rglob("*" + core.PART))), 1)  # temp file exists mid-copy
        job.cancel()
        go.set()
        t.join(5)
        self.assertTrue(job.finished)
        self.assertEqual(list(self.dst.rglob("*")), [])  # no part file, no half file, no empty folders
        self.assertTrue(f.exists())


class ClipboardTests(unittest.TestCase):
    def test_cut_and_copy(self):
        self.assertEqual(core.parse_clipboard("cut\nfile:///a%20b\nfile:///c"), ("move", ["file:///a%20b", "file:///c"]))
        self.assertEqual(core.parse_clipboard("copy\nfile:///a\n"), ("copy", ["file:///a"]))

    def test_plain_uri_list(self):
        self.assertEqual(core.parse_clipboard("# c\r\nfile:///a\r\nfile:///b\r\n"), ("copy", ["file:///a", "file:///b"]))


class TallyTests(Base):
    def test_counts_what_a_copy_takes_along(self):
        self.write("folder/a", b"12345")
        self.write("folder/deep/b", b"123")
        (self.src / "folder" / "empty").mkdir()
        self.write("elsewhere/big", b"x" * 5000)
        (self.src / "folder" / "link").symlink_to(self.src / "elsewhere")  # copied as a link: what it points to does not count
        single = self.write("single", b"1")
        files, size, devices = core.tally([str(self.src / "folder"), str(single)])
        link = os.lstat(self.src / "folder" / "link").st_size
        self.assertEqual((files, size, devices), (4, 5 + 3 + 1 + link, {os.stat(self.src).st_dev: 5 + 3 + 1 + link}))
        with open(self.src / "disk.img", "wb") as image:
            image.truncate(1 << 40)
        _files, size, devices = core.tally([str(self.src / "disk.img")])
        self.assertEqual((size, sum(devices.values())), (1 << 40, 0))  # holes stay holes: the copy needs no room
        with self.assertRaises(OSError):
            core.tally([str(self.src / "folder")], stop=lambda: True)
        with self.assertRaises(OSError):
            core.tally([str(self.src / "gone")])




class TwoPhases(Base):
    """Every file is written first, then every copy is read back; only a checked copy gets its name."""

    def make(self, *names):
        return [self.write(n, n.encode() * 3000) for n in names]

    def test_all_files_are_written_before_the_first_check_and_named_after_it(self):
        events = []

        class Watch(core.Job):
            def _write(self, src, part, size, verify, tick):
                events.append("write " + Path(src).name)
                return super()._write(src, part, size, verify, tick)

            def _hash(self, path, tick, size=None):
                events.append(("check", Path(path).name[0], (self.dst_dir / "a").exists()))
                return super()._hash(path, tick, size)

        Watch.dst_dir = self.dst
        job = self.job(self.make("a", "b"), job_class=Watch, workers=1)
        self.assertEqual(events[:2], ["write a", "write b"])
        self.assertEqual([e[1:] for e in events[2:]], [("a", False), ("b", True)])  # "a" gets its name after its own check
        self.assertEqual(self.status(job), {"a": "verified", "b": "verified"})
        self.assertEqual(job.done, job.total)
        self.assertClean()

    def test_a_move_removes_each_source_after_its_own_check(self):
        seen = []

        class Watch(core.Job):
            def _hash(self, path, tick, size=None):
                seen.append((Path(path).name[0], [p.exists() for p in (a, b)]))
                return super()._hash(path, tick, size)

        a, b = self.make("a", "b")
        with CrossDevice():
            job = self.job([a, b], job_class=Watch, move=True, workers=1)
        self.assertEqual(seen, [("a", [True, True]), ("b", [False, True])])
        self.assertEqual(self.status(job), {"a": "verified", "b": "verified"})
        self.assertFalse(a.exists() or b.exists())

    def test_a_bad_copy_in_a_move_keeps_its_source_and_gets_no_name(self):
        Corrupting.bad = 99
        (a,) = self.make("a")
        with CrossDevice():
            job = self.job([a], job_class=Corrupting, move=True)
        self.assertEqual(self.status(job), {"a": "failed"})
        self.assertTrue(a.exists())
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_a_cancel_between_the_phases_leaves_the_sources_and_no_trace(self):
        class Cancel(core.Job):
            def _hash(self, path, tick, size=None):
                self.cancel()
                return super()._hash(path, tick, size)

        files = self.make("a", "b")
        with CrossDevice():
            job = self.job(files, job_class=Cancel, move=True, workers=1)
        self.assertEqual((job.results, list(self.dst.iterdir())), ([], []))  # the unchecked copies are neither results nor files
        self.assertTrue(all(f.exists() for f in files))

    def test_a_source_that_is_in_a_move_twice_goes_only_after_a_check_and_fails_nowhere(self):
        for _run in range(40):  # search results: a folder and a file inside it, both selected; the workers interleave differently each time
            early = []

            class Watch(core.Job):
                def _release(self, src, dst):
                    early.append(not self.check_pass)
                    return super()._release(src, dst)

            a = self.write("folder/a", b"a" * 3000)
            with CrossDevice():
                job = self.job([a.parent, a], job_class=Watch, move=True, workers=4)
            self.assertEqual(sorted(r.status for r in job.results), ["verified", "verified"])
            self.assertEqual(early, [False, False])  # never while the copies still wait for their check
            self.assertEqual((a.exists(), (self.dst / "a").read_bytes(), (self.dst / "folder/a").read_bytes()), (False, b"a" * 3000, b"a" * 3000))
            self.assertClean()
            shutil.rmtree(self.dst / "folder")
            (self.dst / "a").unlink()

    def test_step_2_does_not_search_the_waiting_copies_after_every_file(self):
        class Watch(core.Job):
            def _check_one(self, result, digest, part):
                waiting.append(len(self._to_check))
                return super()._check_one(result, digest, part)

        waiting = []
        job = self.job(self.make("a", "b", "c"), job_class=Watch, workers=1)
        self.assertEqual((waiting, job._to_check, job._checks), ([3, 3, 3], [], 0))  # the list is left alone while the checks run, and empty at the end
        self.assertEqual(set(self.status(job).values()), {"verified"})
        self.assertClean()

    def test_switching_verification_off_leaves_nothing_to_jump_at_the_end_of_the_copy(self):
        ratio = []

        class Flip(core.Job):
            def _transfer(self, *args):
                out = super()._transfer(*args)
                self.verify = False  # off after the first file, which is waiting for its check
                return out

            def _check_one(self, *args):
                ratio.append(self.done / self.total)
                super()._check_one(*args)

        job = self.job(self.make("a", "b"), job_class=Flip, workers=1)
        self.assertEqual(ratio[0], 1.0)  # the copy is all there is to do: the bar was full before the checks were skipped
        self.assertEqual(self.status(job), {"a": "ok", "b": "ok"})
        self.assertEqual(job.readback, 0)
        self.assertEqual({p.name for p in self.dst.iterdir()}, {"a", "b"})  # the skipped check still names the copy


class LiveVerify(Base):
    """Verification switched on or off while the job runs."""

    def run_flipping(self, start, flip_to, corrupt_first=False):
        class Flip(core.Job):
            def _write(self, src, part, size, verify, tick):
                digest = super()._write(src, part, size, verify, tick)
                if src.endswith("a"):  # the first file is done being written: switch now
                    self.verify = flip_to
                return digest

        for name in "ab":
            self.write(name, name.encode() * 5000)
        job = Flip(core.items_for([str(self.src / "a"), str(self.src / "b")], str(self.dst)), verify=start, workers=1)
        if corrupt_first:
            real = job._verify_late

            def damage_then_verify(r):
                (self.dst / "a").write_bytes(b"x")
                real(r)

            job._verify_late = damage_then_verify
        job.run()
        return job

    def test_retry_replaces_the_bad_copy_the_late_check_left(self):
        for policy in ("skip", "newer", "keep_both"):
            with self.subTest(policy=policy):
                job = self.run_flipping(start=False, flip_to=True, corrupt_first=True)
                failed = [r for r in job.results if r.status == "failed"]
                self.assertEqual([r.kept for r in failed], [True])
                again = core.Job([(r.src, r.dst) for r in failed], verify=True, policy=policy, workers=1, replace={r.dst for r in job.results if r.kept})
                again.run()
                self.assertEqual([r.status for r in again.results], ["verified"])
                self.assertEqual((self.dst / "a").read_bytes(), b"a" * 5000)
                self.assertEqual(sorted(p.name for p in self.dst.iterdir()), ["a", "b"])  # no "(2)" beside it
                for p in self.dst.iterdir():
                    p.unlink()

    def test_switching_on_checks_the_earlier_files_too(self):
        job = self.run_flipping(start=False, flip_to=True)
        self.assertEqual({r.status for r in job.results}, {"verified"})
        self.assertTrue(all(r.digest for r in job.results))
        self.assertEqual(job.done, job.total)

    def test_the_bar_and_the_time_left_do_not_jump_when_verification_is_switched_off_in_a_file(self):
        samples = []

        class Flip(core.Job):
            def _write(self, src, part, size, verify, tick):
                def ticking(n, *skip):
                    tick(n, *skip)
                    if len(samples) == 2:
                        self.verify = False  # while this file is written: its read-back was promised and is dropped now
                    samples.append((self.step_fraction, self.step_left, self.moved))
                return super()._write(src, part, size, verify, ticking)

        self.write("a.bin", os.urandom(12 << 20))
        job = Flip(core.items_for([str(self.src / "a.bin")], str(self.dst)), verify=True, workers=1)
        with mock.patch.object(core, "SYNC_MAX", core.SYNC_MIN):  # a flush, and with it a tick, every MiB: a fast disk would report the file in two
            job.run()
        self.assertGreater(len(samples), 4)
        fractions = [f for f, _left, _moved in samples]
        self.assertEqual(fractions, sorted(fractions))  # never back: the switch must not halve the bar
        lefts = [left for _f, left, _moved in samples]
        self.assertEqual(lefts, sorted(lefts, reverse=True))  # the time left only falls
        self.assertEqual(job.moved, 12 << 20)  # a dropped read-back moved no byte: the speed never sees it

    def test_switched_off_before_step_2_there_is_no_step_2(self):
        class Flip(core.Job):
            def _write(self, src, part, size, verify, tick):
                digest = super()._write(src, part, size, verify, tick)
                if src.endswith("b"):  # the first file was written with verification and waits for its read-back: now it is switched off
                    self.verify = False
                return digest

        for name in "ab":
            self.write(name, name.encode() * 5000)
        job = Flip(core.items_for([str(self.src / "a"), str(self.src / "b")], str(self.dst)), verify=True, workers=1)
        job.run()
        self.assertFalse(job.check_pass)
        self.assertEqual({r.status for r in job.results}, {"ok"})  # copied, not verified, and in place
        self.assertEqual((self.dst / "a").read_bytes(), b"a" * 5000)

    def test_each_file_has_its_own_phase(self):
        seen = {}

        class Watch(core.Job):
            def _write(self, src, part, size, verify, tick):
                seen["write"] = dict(self.phases)
                return super()._write(src, part, size, verify, tick)

            def _hash(self, path, tick, size=None):
                seen["hash"] = dict(self.phases)
                return super()._hash(path, tick, size)

        self.write("a", b"a" * 100)
        job = Watch(core.items_for([str(self.src / "a")], str(self.dst)), verify=True, workers=1)
        self.assertEqual(job.phase, "scan")
        job.run()
        self.assertEqual(seen, {"write": {str(self.src / "a"): "copy"}, "hash": {str(self.src / "a"): "verify"}})
        self.assertEqual(job.phases, {})  # nothing in flight any more

    def test_a_file_still_being_written_decides_the_heading(self):
        job = core.Job([])
        job.stage = "copy"
        job.phases = {"big.iso": "copy", "small": "verify"}  # a small file verified while the big one is still written
        self.assertEqual(job.phase, "copy")
        job.phases = {"small": "verify"}
        self.assertEqual(job.phase, "verify")

    def test_bytes_are_counted_block_by_block(self):
        self.write("a", b"a" * 1000)
        job = core.Job(core.items_for([str(self.src / "a")], str(self.dst)), verify=True, workers=1)
        job.run()
        self.assertEqual((Path(job.current).name, job.written, job.readback), ("a", 1000, 1000))  # so the speed is right mid-file

    def test_files_are_planned_a_to_z(self):
        for name in ("b", "C", "a"):
            self.write(name, b"x")
        job = core.Job(core.items_for([str(self.src / n) for n in ("b", "C", "a")], str(self.dst)))
        job.run()
        self.assertEqual([Path(f[0]).name for f in job.files], ["a", "b", "C"])

    def test_late_check_finds_a_bad_copy(self):
        job = self.run_flipping(start=False, flip_to=True, corrupt_first=True)
        self.assertEqual({Path(r.src).name: r.status for r in job.results}, {"a": "failed", "b": "verified"})

    def test_switching_off_stops_a_readback_that_is_already_running(self):
        class Flip(core.Job):
            def _hash(self, path, tick, size=None):
                def off_after_a_chunk(n, skipped=0):
                    tick(n, skipped)
                    self.verify = False
                return super()._hash(path, off_after_a_chunk, size)

        self.write("a", b"a" * 5000)
        with mock.patch.object(core, "CHUNK", 1000):
            job = Flip(core.items_for([str(self.src / "a")], str(self.dst)), verify=True, workers=1)
            job.run()
        self.assertEqual([(r.status, r.digest) for r in job.results], [("ok", "")])  # copied, not checked
        self.assertEqual(job.readback, 1000)  # one chunk read, then it stopped
        self.assertEqual(job.done, job.total)  # the unread rest counts as done
        self.assertEqual((self.dst / "a").read_bytes(), b"a" * 5000)

    def test_switching_off_skips_the_readback_of_the_running_file_too(self):
        job = self.run_flipping(start=True, flip_to=False)
        self.assertEqual({Path(r.src).name: r.status for r in job.results}, {"a": "ok", "b": "ok"})
        self.assertEqual(job.readback, 0)
        self.assertEqual(job.done, job.total)


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for name, path in (("CONFIG_FILE", self.tmp / "x" / "settings.json"), ("SCRIPTS_DIR", self.tmp / "scripts"),
                           ("ACCELS_FILE", self.tmp / "nautilus" / "scripts-accels"),  # a reset rewrites the shortcuts too
                           ("EXTENSION_FILE", self.tmp / "ext" / "trustcopy.py"), ("MENU_FILE", self.tmp / "data" / "menu.json"),
                           ("FORKS", {"nemo": self.tmp / "nemo", "caja": self.tmp / "caja"})):  # never the real folders
            patcher = mock.patch.object(desktop, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(i18n.set_language, "en")

    def test_update_check(self):
        """Versions compare as numbers, a bad answer is refused, the weekly check is off by default and waits a week."""
        self.assertGreater(desktop.version_tuple("v1.10"), desktop.version_tuple("1.9"))
        self.assertIsNone(desktop.version_tuple("latest"))
        self.assertIsNone(desktop.version_tuple("1.2-beta"))

        def answer(tag, url="https://github.com/DigitGram/trustcopy/releases/tag/v9"):
            return contextlib.nullcontext(io.BytesIO(json.dumps({"tag_name": tag, "html_url": url}).encode()))
        with mock.patch("urllib.request.urlopen", return_value=answer("v99.0")):
            self.assertEqual(desktop.newer_release()[0], "99.0")
        with mock.patch("urllib.request.urlopen", return_value=answer("v" + core.__version__)):
            self.assertIsNone(desktop.newer_release())  # the same version is not news
        for bad in (answer("nightly"), answer("v99", "https://evil.example/")):
            with mock.patch("urllib.request.urlopen", return_value=bad), self.assertRaises(ValueError):
                desktop.newer_release()
        self.assertFalse(desktop.update_due())  # off by default
        desktop.set_option("update_check", True)
        self.assertTrue(desktop.update_due())
        desktop.set_option("update_last", int(time.time()))
        self.assertFalse(desktop.update_due())
        self.assertTrue(desktop.update_due(time.time() + desktop.UPDATE_INTERVAL + 1))
        with mock.patch("os.path.exists", return_value=True):  # in a Flatpak the store updates
            self.assertFalse(desktop.update_due(time.time() + 10 * desktop.UPDATE_INTERVAL))

    def test_reset_returns_to_the_defaults(self):
        desktop.set_option("algo", "sha256")
        desktop.set_option("verify", False)
        self.assertEqual(desktop.load_config()["algo"], "sha256")
        self.assertIsNone(desktop.reset_config())
        self.assertEqual(desktop.load_config(), desktop.DEFAULTS)
        self.assertIsNone(desktop.reset_config())  # nothing saved: still fine

    def test_the_last_target_folders_are_remembered(self):
        for name in ("/a", "/b", "/a", "/c", "/d"):
            desktop.remember_target(name)
        self.assertEqual(desktop.recent_targets(), ["/d", "/c", "/a"])  # the newest first, none twice, three at most
        desktop.reset_config()
        self.assertEqual(desktop.recent_targets(), [])
        desktop.set_option("recent", [5, "relative", "/a\0b", "/x\ud800", "/fine"])  # edited by hand
        self.assertEqual(desktop.recent_targets(), ["/fine"])

    def test_the_room_of_a_target_folder(self):
        free, device = desktop.target_room(str(self.tmp))
        self.assertEqual(device, os.stat(self.tmp).st_dev)
        self.assertGreater(free, 0)
        self.assertIsNone(desktop.target_room(str(self.tmp / "gone")))
        with mock.patch("shutil.disk_usage", return_value=types.SimpleNamespace(total=0, free=0)):  # a phone does not tell
            self.assertEqual(desktop.target_room(str(self.tmp)), (None, device))

    def test_reset_also_resets_the_language_and_the_entries(self):
        german_system = {"LANGUAGE": "", "LC_ALL": "", "LC_MESSAGES": "", "LANG": "de_DE.UTF-8"}  # whatever this machine speaks
        with mock.patch.dict(os.environ, german_system):
            desktop.set_option("language", "en")
            desktop.set_option("menu", "folder")
            self.assertIsNone(desktop.reset_config())
            self.assertEqual(i18n._current, "de")
            self.assertEqual(sorted(p.name for p in desktop.SCRIPTS_DIR.iterdir()), sorted(p.name for p in desktop.menu_entries()))
            self.assertEqual(desktop.menu_entries()[0].name, "TrustCopy: Kopieren nach …")

    def test_reset_without_a_saved_file_creates_nothing(self):
        self.assertIsNone(desktop.reset_config())  # not even the settings folder exists yet
        self.assertFalse(desktop.CONFIG_FILE.parent.exists())

    def test_reset_keeps_a_settings_file_that_is_a_link(self):
        real = self.tmp / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_text('{"algo": "sha256"}')
        desktop.CONFIG_FILE.parent.mkdir()
        desktop.CONFIG_FILE.symlink_to(real)
        self.assertIsNone(desktop.reset_config())
        self.assertTrue(desktop.CONFIG_FILE.is_symlink())
        self.assertEqual(desktop.load_config(), desktop.DEFAULTS)
        self.assertEqual(json.loads(real.read_text()), {})  # the file behind the link was emptied, not replaced

    def test_every_algorithm_hashes_like_its_standard(self):
        for algo, digest in (("crc32", "352441c2"), ("sha256", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")):
            h = core.ALGOS[algo]()
            h.update(b"abc")
            self.assertEqual(h.digest().hex(), digest)

    def test_only_deviations_from_the_defaults_are_saved(self):
        desktop.set_option("algo", "sha256")
        desktop.set_option("verify", True)  # equals its default
        self.assertEqual(json.loads(desktop.CONFIG_FILE.read_text()), {"algo": "sha256"})
        desktop.set_option("algo", desktop.DEFAULTS["algo"])  # back to the default: nothing left to remember
        self.assertEqual(json.loads(desktop.CONFIG_FILE.read_text()), {})

    def test_invalid_saved_values_fall_back_to_the_defaults(self):
        desktop.CONFIG_FILE.parent.mkdir()
        for bad in ({"algo": "md5"}, {"after": "never"}, {"conflict": 3}, {"menu": "tree"}, {"verify": "yes"},
                    {"language": "xx"}, {"details": 1}, {"columns": "name"}, [1, 2], "text", None):
            desktop.CONFIG_FILE.write_text(json.dumps(bad))
            self.assertEqual(desktop.load_config(), desktop.DEFAULTS, bad)
        desktop.CONFIG_FILE.write_text(json.dumps({"algo": "sha256", "after": "never", "unknown": 1}))
        self.assertEqual(desktop.load_config(), {**desktop.DEFAULTS, "algo": "sha256"})  # the valid part is kept

    def test_names_that_are_no_utf8_neither_stop_a_save_nor_a_label(self):
        self.assertEqual(desktop.shown(os.fsdecode(b"M\xe4rz.txt")), "M\ufffdrz.txt")
        self.assertEqual(desktop.shown("März"), "März")
        with tempfile.TemporaryDirectory() as tmp:
            desktop.write_atomic(os.path.join(tmp, "x"), os.fsdecode(b"M\xe4rz") + "\n")
            self.assertEqual(sorted(os.listdir(tmp)), ["x"])  # written, and no .part left

    def test_a_planted_part_link_is_not_written_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp, "victim")
            victim.write_text("precious\n")
            os.symlink(victim, Path(tmp, "x.part"))
            desktop.write_atomic(os.path.join(tmp, "x"), "new\n")
            self.assertEqual((victim.read_text(), Path(tmp, "x").read_text()), ("precious\n", "new\n"))
            self.assertFalse(Path(tmp, "x").is_symlink())

    def test_desktop_starters_quote_the_launcher(self):
        for template in (SRC.parent / "data").glob("*.desktop.in"):
            lines = [l for l in template.read_text().splitlines() if l.startswith("Exec=")]
            self.assertTrue(lines and all(l.startswith('Exec="@LAUNCHER@"') for l in lines), template.name)  # a home path may hold a space

    def test_saving_is_atomic_keeps_mode_and_links(self):
        desktop.set_option("algo", "sha256")
        desktop.CONFIG_FILE.chmod(0o600)
        desktop.set_option("verify", False)
        self.assertEqual(stat.S_IMODE(desktop.CONFIG_FILE.stat().st_mode), 0o600)
        self.assertEqual(os.listdir(desktop.CONFIG_FILE.parent), ["settings.json"])  # no .part left behind
        real = self.tmp / "dotfiles" / "settings.json"
        real.parent.mkdir()
        desktop.CONFIG_FILE.replace(real)
        desktop.CONFIG_FILE.symlink_to(real)
        desktop.set_option("conflict", "skip")
        self.assertTrue(desktop.CONFIG_FILE.is_symlink())
        self.assertEqual(json.loads(real.read_text())["conflict"], "skip")

    def test_blake2b_of_an_older_version_reads_as_sha256(self):
        desktop.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        desktop.CONFIG_FILE.write_text('{"algo": "blake2b", "verify": false}')
        cfg = desktop.load_config()
        self.assertEqual((cfg["algo"], cfg["verify"]), ("sha256", False))

    def test_a_save_is_on_the_disk_before_it_gets_its_name(self):
        events, real = [], os.replace
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(desktop.os, "fsync", side_effect=lambda fd: events.append("flush")), \
                mock.patch.object(desktop.os, "replace", side_effect=lambda a, b: (events.append("name"), real(a, b))):
            desktop.write_atomic(os.path.join(tmp, "x"), "new\n")
        self.assertEqual(events, ["flush", "name"])  # a power cut in between leaves the old file, never an empty one

    def test_a_failing_save_keeps_the_old_file_and_leaves_no_part_behind(self):
        desktop.set_option("algo", "sha256")
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            self.assertIn("disk full", desktop.set_option("conflict", "skip"))
        self.assertEqual(json.loads(desktop.CONFIG_FILE.read_text()), {"algo": "sha256"})
        self.assertEqual(os.listdir(desktop.CONFIG_FILE.parent), ["settings.json"])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_an_unwritable_folder_gives_an_error_text(self):
        desktop.CONFIG_FILE.parent.mkdir()
        desktop.CONFIG_FILE.parent.chmod(0o500)
        self.addCleanup(desktop.CONFIG_FILE.parent.chmod, 0o700)
        self.assertIsInstance(desktop.set_option("algo", "sha256"), str)

    def test_language_follows_gettext_with_a_fallback_to_the_locale(self):
        def detect(**env):
            with mock.patch.dict(os.environ, {"LANGUAGE": "", "LC_ALL": "", "LC_MESSAGES": "", "LANG": "", **env}):
                return i18n.detect()
        self.assertEqual(detect(LANGUAGE="nds:de", LANG="en_US.UTF-8"), "de")  # every entry of the list
        self.assertEqual(detect(LANGUAGE="xx:yy", LANG="fr_FR.UTF-8"), "fr")  # gettext would give up here, we use the locale
        self.assertEqual(detect(LC_ALL="es_ES.UTF-8", LANG="de_DE.UTF-8"), "es")  # LC_ALL beats LANG
        self.assertEqual(detect(LC_ALL="C", LANG="de_DE.UTF-8"), "en")  # the usual way to force English
        for locale in ("C", "C.UTF-8", "POSIX"):
            self.assertEqual(detect(LANGUAGE="de", LC_ALL=locale), "en", locale)  # LANGUAGE counts for no locale but a real one
        self.assertEqual(detect(LANG="C"), "en")
        self.assertEqual(detect(LANGUAGE="de"), "en")  # no locale at all is "C"
        self.assertEqual(detect(), "en")


class Results(Base):
    def test_results_carry_size_and_checksum(self):
        self.write("a", b"hello")
        job = self.job([self.src / "a"], algo="sha256")
        (r,) = job.results
        self.assertEqual((r.status, r.size), ("verified", 5))
        self.assertEqual(r.digest, hashlib.sha256(b"hello").hexdigest())
        self.assertEqual(job.files[0][3], 5)  # the plan is public for the file list

    def test_no_checksum_without_verification(self):
        self.write("a", b"hello")
        self.assertEqual(self.job([self.src / "a"], verify=False).results[0].digest, "")


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, path in (("SCRIPTS_DIR", Path(tmp.name, "scripts")), ("CONFIG_FILE", Path(tmp.name, "settings.json")),
                           ("ACCELS_FILE", Path(tmp.name, "nautilus", "scripts-accels")),
                           ("EXTENSION_FILE", Path(tmp.name, "ext", "trustcopy.py")), ("MENU_FILE", Path(tmp.name, "data", "menu.json")),
                           ("FORKS", {"nemo": Path(tmp.name, "nemo"), "caja": Path(tmp.name, "caja")})):  # never the real folders
            patcher = mock.patch.object(desktop, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(i18n.set_language, "en")

    def names(self):
        return sorted(p.name for p in desktop.SCRIPTS_DIR.iterdir())

    def test_the_extension_offers_only_what_fits(self):
        import nautilus_ext
        self.assertEqual(nautilus_ext.entries_for(["file:///a"], False, False), ["copy", "move"])
        self.assertEqual(nautilus_ext.entries_for(["file:///a"], False, True), ["copy", "move"])
        self.assertEqual(nautilus_ext.entries_for([], True, True), ["paste"])  # the folder background, with files on the clipboard
        self.assertEqual(nautilus_ext.entries_for([], True, False), [])
        self.assertEqual(nautilus_ext.entries_for([], False, True), [])

    def test_the_extension_hands_over_any_number_of_files(self):
        import nautilus_ext
        with tempfile.TemporaryDirectory() as tmp:
            launcher, out = Path(tmp, "launcher"), Path(tmp, "out")
            launcher.write_text(f'#!/bin/sh\ncat > "{out}.part"; echo "$@" >> "{out}.part"; mv "{out}.part" "{out}"\n')
            launcher.chmod(0o755)
            uris = [f"file:///{'x' * 80}{n}" for n in range(40_000)]
            nautilus_ext.start(str(launcher), ["copy", "--stdin"], uris)
            end = time.monotonic() + 10
            while not out.exists() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertEqual(out.read_text(), "\n".join(uris) + "copy --stdin\n")
            nautilus_ext.start(str(launcher) + "-gone", ["copy"], [])  # must not raise inside Files

    def test_with_the_extension_on_there_are_no_scripts_and_no_shortcuts_and_back(self):
        with mock.patch.object(desktop, "extension_available", lambda: True):
            self.assertIsNone(desktop.set_option("shortcuts", True))
            self.assertTrue(desktop.ACCELS_FILE.is_file())
            before = desktop.files_setup()["nautilus"]
            self.assertIsNone(desktop.set_option("extension", True))
            self.assertEqual(self.names(), [])  # no double entries
            self.assertFalse(desktop.ACCELS_FILE.exists())  # Files binds keys to scripts only
            text = desktop.EXTENSION_FILE.read_text()
            self.assertEqual(text.splitlines()[1], desktop.MARKER)
            menu = json.loads(desktop.MENU_FILE.read_text())
            self.assertEqual((menu["name"], menu["labels"]["paste"]), ("TrustCopy", "Paste from clipboard"))
            self.assertNotEqual(desktop.files_setup()["nautilus"], before)  # Files has to restart
            same = desktop.files_setup()["nautilus"]
            desktop.set_option("menu_name", "  My   copy ")  # a new name needs no restart: it is read when the menu opens
            self.assertEqual(json.loads(desktop.MENU_FILE.read_text())["name"], "My copy")
            self.assertEqual(desktop.files_setup()["nautilus"], same)
            self.assertIsNone(desktop.set_option("extension", False))
            self.assertFalse(desktop.EXTENSION_FILE.exists() or desktop.MENU_FILE.exists())
            self.assertEqual(len(self.names()), 3)
            self.assertTrue(desktop.ACCELS_FILE.is_file())  # the shortcuts are back

    def test_a_file_that_is_not_ours_is_never_replaced_by_the_extension(self):
        with mock.patch.object(desktop, "extension_available", lambda: True):
            desktop.EXTENSION_FILE.parent.mkdir(parents=True)
            desktop.EXTENSION_FILE.write_text("# somebody else's extension\n")
            error = desktop.set_option("extension", True)
            self.assertTrue(error and str(desktop.EXTENSION_FILE) in error)
            self.assertEqual(desktop.EXTENSION_FILE.read_text(), "# somebody else's extension\n")
            self.assertFalse(desktop.MENU_FILE.exists())
            self.assertFalse(desktop.load_config()["extension"])  # the setting does not claim what did not happen
            self.assertEqual(len(self.names()), 3)  # the Scripts entries stay

    def test_when_python3_nautilus_goes_away_the_scripts_come_back(self):
        with mock.patch.object(desktop, "extension_available", lambda: True):
            desktop.set_option("extension", True)
            self.assertTrue(desktop.EXTENSION_FILE.is_file())
            self.assertEqual(list(desktop.SCRIPTS_DIR.glob("*")), [])  # nothing in the Scripts folder (it may not even exist)
        with mock.patch.object(desktop, "extension_available", lambda: False):
            desktop.sync_entries()
            self.assertEqual(len(self.names()), 3)
            self.assertFalse(desktop.EXTENSION_FILE.exists() or desktop.MENU_FILE.exists())
            desktop.sync_entries()  # nothing left to do
            self.assertEqual(len(self.names()), 3)

    def test_an_update_replaces_the_copy_of_the_extension(self):
        with mock.patch.object(desktop, "extension_available", lambda: True), mock.patch.object(desktop, "PACKAGED", True):
            desktop.sync_entries()
            self.assertFalse(desktop.EXTENSION_FILE.exists())  # the setting is off
            desktop.set_option("extension", True)
            older = f"#!/usr/bin/python3\n{desktop.MARKER}\n# an older version\n"
            desktop.EXTENSION_FILE.write_text(older)
            desktop.MENU_FILE.write_text("{}")
            with mock.patch.object(desktop, "PACKAGED", False):  # a checkout leaves it alone
                desktop.sync_entries()
                self.assertEqual(desktop.EXTENSION_FILE.read_text(), older)
            desktop.sync_entries()
            self.assertEqual(desktop.EXTENSION_FILE.read_text(), desktop._extension_text())
            self.assertEqual(desktop.MENU_FILE.read_text(), "{}")  # this start may have another language
            desktop.EXTENSION_FILE.write_text("# somebody else's extension\n")
            desktop.sync_entries()
            self.assertEqual(desktop.EXTENSION_FILE.read_text(), "# somebody else's extension\n")

    def test_a_fork_linked_to_the_files_folder_keeps_its_entries_with_the_extension_on(self):
        desktop.SCRIPTS_DIR.mkdir()
        desktop.FORKS["nemo"].symlink_to(desktop.SCRIPTS_DIR)
        with mock.patch.object(desktop, "extension_available", lambda: True), \
                mock.patch.object(desktop.shutil, "which", lambda name: "/usr/bin/nemo" if name == "nemo" else None):
            self.assertIsNone(desktop.set_option("extension", True))
            self.assertEqual(len(self.names()), 3)  # Nemo has no extension: it needs them

    def test_a_hand_edited_menu_name_is_tidied_when_it_is_read(self):
        desktop.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        desktop.CONFIG_FILE.write_text(json.dumps({"menu_name": "  a \n  b " + "x" * 100}))
        name = desktop.load_config()["menu_name"]
        self.assertTrue(name.startswith("a b x") and len(name) == 40)

    def test_the_extension_survives_a_bad_menu_file_and_shows_a_plain_underscore(self):
        import nautilus_ext
        if nautilus_ext.Nautilus is None:  # CI without python3-nautilus
            self.skipTest("no python3-nautilus")
        menu_file = desktop.MENU_FILE
        menu_file.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(nautilus_ext, "MENU_FILE", menu_file):
            menu = nautilus_ext.TrustCopyMenu()
            self.assertEqual(menu._menu(["file:///a"], False), [])  # not written yet
            for text in ("[]", "{}", "not json", '{"name": 1, "labels": []}'):
                menu_file.write_text(text)
                self.assertEqual(menu._menu(["file:///a"], False), [], text)
            menu_file.write_text(json.dumps({"launcher": "/bin/true", "name": "My_copy", "labels": {"copy": "c", "move": "m", "paste": "p"}}))
            items = menu._menu(["file:///a"], False)
            self.assertEqual([i.props.label for i in items], ["My__copy"])  # "__" is a plain underscore in a GTK menu

    def test_without_python3_nautilus_the_extension_setting_changes_nothing(self):
        with mock.patch.object(desktop, "extension_available", lambda: False):
            self.assertIsNone(desktop.set_option("extension", True))
            self.assertFalse(desktop.EXTENSION_FILE.exists())
            self.assertEqual(len(self.names()), 3)

    def test_removing_the_entries_also_removes_the_extension_but_not_a_foreign_file(self):
        with mock.patch.object(desktop, "extension_available", lambda: True):
            desktop.set_option("extension", True)
            desktop.install_scripts(remove_only=True)
            self.assertFalse(desktop.EXTENSION_FILE.exists())
            desktop.EXTENSION_FILE.write_text("# somebody else's\n")
            desktop.install_scripts(remove_only=True)
            self.assertEqual(desktop.EXTENSION_FILE.read_text(), "# somebody else's\n")

    def test_scripts_are_named_in_the_current_language_and_replaced_on_change(self):
        i18n.set_language("de")
        self.assertIsNone(desktop.install_scripts())
        self.assertEqual(self.names(), ["TrustCopy: Aus der Zwischenablage einfügen", "TrustCopy: Kopieren nach …", "TrustCopy: Verschieben nach …"])
        i18n.set_language("en")
        desktop.install_scripts()
        self.assertEqual(self.names(), ["TrustCopy: Copy to…", "TrustCopy: Move to…", "TrustCopy: Paste from clipboard"])
        script = desktop.SCRIPTS_DIR / "TrustCopy: Copy to…"
        self.assertTrue(script.stat().st_mode & stat.S_IXUSR)
        self.assertIn(" copy --", script.read_text())
        desktop.install_scripts(remove_only=True)
        self.assertEqual(self.names(), [])

    def test_menu_entries_follow_style_and_language(self):
        i18n.set_language("en")
        flat = desktop.menu_entries()
        desktop.set_option("menu", "folder")
        folder = desktop.menu_entries()
        self.assertEqual([p.parent.name for p in folder], ["TrustCopy"] * 3)
        self.assertNotEqual(flat, folder)
        i18n.set_language("de")
        self.assertNotEqual(desktop.menu_entries(), folder)  # a language change renames them too, so Files has to restart
        i18n.set_language("en")
        desktop.set_option("menu", "scripts")
        self.assertEqual(desktop.menu_entries(), flat)

    def test_submenu_style_and_back(self):
        desktop.set_option("menu", "folder")
        desktop.install_scripts()
        self.assertEqual(self.names(), ["TrustCopy"])
        self.assertEqual(sorted(p.name for p in (desktop.SCRIPTS_DIR / "TrustCopy").iterdir()), ["Copy to…", "Move to…", "Paste from clipboard"])
        desktop.set_option("menu", "scripts")
        desktop.install_scripts()
        self.assertEqual(self.names(), ["TrustCopy: Copy to…", "TrustCopy: Move to…", "TrustCopy: Paste from clipboard"])  # folder is gone
        desktop.install_scripts(remove_only=True)
        self.assertEqual(self.names(), [])

    def test_forks_get_entries_only_when_installed_and_lose_them_always(self):
        nemo, caja = desktop.FORKS["nemo"], desktop.FORKS["caja"]
        caja.mkdir()
        (caja / "TrustCopy: Copy to…").write_text(desktop.script_text("copy"))  # left from when Caja was installed
        (caja / "My own script").write_text("#!/bin/sh\n")
        with mock.patch.object(core.shutil, "which", lambda name: "/usr/bin/nemo" if name == "nemo" else None):
            self.assertIsNone(desktop.install_scripts())
        self.assertEqual(sorted(p.name for p in nemo.iterdir()), self.names())
        for name in self.names():
            self.assertEqual((nemo / name).read_text(), (desktop.SCRIPTS_DIR / name).read_text())  # one text for every manager
        self.assertEqual([p.name for p in caja.iterdir()], ["My own script"])  # not installed: ours went, the user's stays
        desktop.install_scripts(remove_only=True)
        self.assertEqual(list(nemo.iterdir()), [])

    def test_an_entry_reads_the_selection_of_whichever_manager_started_it(self):
        fake = desktop.SCRIPTS_DIR.parent / "fake"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')  # stands for the launcher: prints what the entry hands it
        fake.chmod(0o755)
        with mock.patch.object(desktop, "LAUNCHER", fake):
            self.assertIsNone(desktop.install_scripts())
        for var in ("NAUTILUS", "NEMO", "CAJA"):
            for title, args in (("Copy to…", ["copy", "--", "file:///a b", "file:///it's $x"]), ("Paste from clipboard", ["paste", "--to", "file:///here"])):
                with self.subTest(var=var, title=title):
                    env = {"PATH": os.environ["PATH"], f"{var}_SCRIPT_SELECTED_URIS": "file:///a b\nfile:///it's $x", f"{var}_SCRIPT_CURRENT_URI": "file:///here"}
                    out = subprocess.run([str(desktop.SCRIPTS_DIR / ("TrustCopy: " + title))], env=env, capture_output=True, text=True).stdout
                    self.assertEqual(out.split("\n")[:-1], args)

    def test_a_forks_folder_linked_to_the_files_one_keeps_its_entries(self):
        desktop.FORKS["nemo"].symlink_to(desktop.SCRIPTS_DIR)  # a common tip: one folder for both managers
        for installed in (False, True):
            with mock.patch.object(core.shutil, "which", lambda name: "/usr/bin/nemo" if installed and name == "nemo" else None):
                self.assertIsNone(desktop.install_scripts())
            self.assertEqual(len(self.names()), 3, installed)

    def test_a_symlink_loop_as_a_scripts_folder_is_an_error_text_not_a_crash(self):
        desktop.FORKS["nemo"].parent.mkdir(parents=True, exist_ok=True)
        desktop.FORKS["nemo"].symlink_to(desktop.FORKS["nemo"])  # points at itself
        with mock.patch.object(core.shutil, "which", lambda name: "/usr/bin/nemo"):  # installed: its folder is needed (Python 3.13 resolves a loop without an error)
            self.assertIsInstance(desktop.install_scripts(), str)

    def accels(self):
        return desktop.ACCELS_FILE.read_text().splitlines() if desktop.ACCELS_FILE.exists() else []

    def test_shortcuts_are_written_renamed_with_the_language_and_removed(self):
        i18n.set_language("en")
        self.assertIsNone(desktop.set_option("shortcuts", True))
        self.assertEqual(self.accels(), [desktop.ACCELS_BEGIN, "<Primary><Alt>c TrustCopy: Copy to…", "<Primary><Alt>x TrustCopy: Move to…",
                                         "<Primary><Alt>v TrustCopy: Paste from clipboard", desktop.ACCELS_END])
        i18n.set_language("de")
        desktop.install_scripts()  # what a language change does
        self.assertEqual(len(self.accels()), 5)  # replaced, not added to
        self.assertIn("<Primary><Alt>c TrustCopy: Kopieren nach …", self.accels())
        desktop.install_scripts(remove_only=True)
        self.assertEqual(self.accels(), [])
        desktop.install_scripts()  # enabled still: the next integrate brings them back
        self.assertEqual(len(self.accels()), 5)
        self.assertIsNone(desktop.set_option("shortcuts", False))
        self.assertFalse(desktop.ACCELS_FILE.exists())  # nothing but our block was in it

    def test_shortcuts_in_the_submenu_style_use_the_plain_names(self):
        desktop.set_option("menu", "folder")
        desktop.set_option("shortcuts", True)
        self.assertIn("<Primary><Alt>c Copy to…", self.accels())

    def test_a_shortcut_change_restarts_only_files_a_menu_change_every_file_manager(self):
        def changed():
            after = desktop.files_setup()
            return [fm for fm in after if after[fm] != before[fm]]

        before = desktop.files_setup()
        desktop.set_option("shortcuts", True)
        self.assertEqual(changed(), ["nautilus"])  # Nemo and Caja do not read our shortcuts
        before = desktop.files_setup()
        desktop.set_option("menu", "folder")
        self.assertEqual(changed(), ["nautilus", "nemo", "caja"])

    def test_shortcuts_leave_foreign_lines_alone_and_skip_keys_that_are_taken(self):
        desktop.ACCELS_FILE.parent.mkdir()
        desktop.ACCELS_FILE.write_text("<Control><alt>X My script\n# note\n<Primary>F2 Other")  # no final newline, another spelling
        note = desktop.set_option("shortcuts", True)
        self.assertIn("Ctrl+Alt+X", note)
        self.assertNotIn("Ctrl+Alt+C", note)
        lines = self.accels()
        self.assertEqual(lines[:3], ["<Control><alt>X My script", "# note", "<Primary>F2 Other"])
        self.assertEqual(sum("TrustCopy" in line and not line.startswith("#") for line in lines), 2)  # copy and paste, not move
        desktop.set_option("shortcuts", False)
        self.assertEqual(self.accels(), ["<Control><alt>X My script", "# note", "<Primary>F2 Other"])

    def test_shortcuts_skip_keys_that_gnome_uses(self):
        with mock.patch.object(desktop, "gnome_shortcuts", return_value={desktop.accel_key("<Alt><Control>v")}):
            note = desktop.set_option("shortcuts", True)
        self.assertIn("Ctrl+Alt+V", note)
        self.assertEqual(len([line for line in self.accels() if not line.startswith("#")]), 2)

    def test_chosen_keys_are_written_and_a_bad_choice_falls_back_to_the_default(self):
        desktop.set_option("shortcuts", True)
        self.assertIsNone(desktop.set_option("keys", {"copy": "<Control><Alt>k", "move": "nonsense", "paste": 5}))
        self.assertEqual(desktop.shortcut_keys(), {**desktop.ACCEL_DEFAULTS, "copy": "<Control><Alt>k"})
        self.assertIn("<Control><Alt>k TrustCopy: Copy to…", self.accels())
        self.assertIn("<Primary><Alt>x TrustCopy: Move to…", self.accels())
        self.assertEqual(json.loads(desktop.CONFIG_FILE.read_text())["keys"]["copy"], "<Control><Alt>k")

    def test_reset_switches_the_shortcuts_off_and_brings_the_default_keys_back(self):
        desktop.set_option("shortcuts", True)
        desktop.set_option("keys", {"copy": "<Control><Alt>k"})
        desktop.ACCELS_FILE.write_text(desktop.ACCELS_FILE.read_text() + "<Primary>F2 Mine\n")
        self.assertIsNone(desktop.reset_config())
        config = desktop.load_config()
        self.assertEqual((config["shortcuts"], config["keys"]), (False, {}))
        self.assertEqual(desktop.shortcut_keys(), desktop.ACCEL_DEFAULTS)
        self.assertEqual(self.accels(), ["<Primary>F2 Mine"])  # our block is gone, the user's line stays

    def test_key_problems(self):
        with mock.patch.object(desktop, "gnome_shortcuts", return_value={desktop.accel_key("<Super>t")}):
            self.assertIsNone(desktop.key_problem("<Primary><Alt>k", "copy"))
            self.assertIsNone(desktop.key_problem("<Primary><Alt>c", "copy"))  # its own key is no conflict
            self.assertTrue(desktop.key_problem("<Primary><Alt>x", "copy"))  # the key of another action
            self.assertTrue(desktop.key_problem("<Super>t", "copy"))  # GNOME's
            self.assertTrue(desktop.key_problem("<Primary>h", "copy"))  # Files' own
            self.assertTrue(desktop.key_problem("k", "copy"))  # a bare letter
            self.assertTrue(desktop.key_problem("<Shift>k", "copy"))
            desktop.ACCELS_FILE.parent.mkdir()
            desktop.ACCELS_FILE.write_text("<Control><Alt>K My script\n")
            self.assertTrue(desktop.key_problem("<Primary><Alt>k", "copy"))  # another script's

    def test_a_key_is_one_key_whatever_its_spelling(self):
        self.assertEqual(desktop.accel_key("<Control><Alt>X"), desktop.accel_key("<alt><Primary>x"))
        self.assertNotEqual(desktop.accel_key("<Primary>x"), desktop.accel_key("<Primary><Shift>x"))
        self.assertIsNone(desktop.accel_key("disabled"))
        self.assertIsNone(desktop.accel_key(""))
        self.assertEqual(desktop.accel_label("<Control><alt>x"), "Ctrl+Alt+X")
        self.assertEqual(desktop.accel_label("<shift><Primary>Page_Up"), "Ctrl+Shift+Page_Up")

    def test_keys_left_out_are_a_note_not_an_error(self):
        desktop.ACCELS_FILE.parent.mkdir()
        desktop.ACCELS_FILE.write_text("<Control><alt>X My script\n")
        note = desktop.set_option("shortcuts", True)
        self.assertIsInstance(note, desktop.Note)  # the installer must not take it for a failure
        with mock.patch.object(desktop, "install_scripts", return_value=note), mock.patch.object(sys, "argv", ["trustcopy", "integrate"]):
            import trustcopy
            self.assertEqual(trustcopy.main(), 0)
        with mock.patch.object(desktop, "install_scripts", return_value="disk full"), mock.patch.object(sys, "argv", ["trustcopy", "integrate"]):
            self.assertEqual(trustcopy.main(), 1)

    def test_a_package_installed_again_creates_the_entries_again(self):
        import trustcopy

        def run(*argv):
            with mock.patch.object(sys, "argv", ["trustcopy", "integrate", *argv]):
                self.assertEqual(trustcopy.main(), 0)
        run("--remove", "--forget")
        self.assertFalse(desktop.CONFIG_FILE.exists())  # a user who never started it gets no settings file from the removal
        with mock.patch.object(desktop, "PACKAGED", True):
            self.assertTrue(desktop.first_run_entries())
            desktop.set_option("sound", not desktop.DEFAULTS["sound"])
            run("--remove")  # by hand, the package stays: the next start does not bring them back
            self.assertFalse(desktop.first_run_entries())
            run("--remove", "--forget")
            self.assertEqual(self.names(), [])
            self.assertTrue(desktop.first_run_entries())
        self.assertEqual((len(self.names()), desktop.load_config()["sound"]), (3, not desktop.DEFAULTS["sound"]))

    def test_a_package_that_replaces_an_older_one_creates_missing_entries(self):
        desktop.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        desktop.CONFIG_FILE.write_text('{"integrated": true}')  # 1.7 left this behind when it was removed
        with mock.patch.object(desktop, "PACKAGED", True):
            self.assertTrue(desktop.first_run_entries())
            self.assertEqual(len(self.names()), 3)
            desktop.CONFIG_FILE.write_text('{"integrated": true}')  # an update: they are there
            self.assertFalse(desktop.first_run_entries())  # nothing new, so no offer to restart Files
            desktop.CONFIG_FILE.write_text('{"integrated": true}')
            with mock.patch.object(desktop, "install_accels", return_value=desktop.Note("a key is taken")):
                desktop.first_run_entries()
            self.assertTrue(desktop.load_config()["entries_created"])  # else every start would do it again

    def test_switching_off_keeps_a_linked_shortcuts_file_a_link(self):
        real = Path(desktop.ACCELS_FILE.parent.parent, "dotfiles-accels")
        desktop.ACCELS_FILE.parent.mkdir()
        real.write_text("")  # nothing but our block will be in it, so switching off takes the branch that deletes a file
        desktop.ACCELS_FILE.symlink_to(real)
        desktop.set_option("shortcuts", True)
        self.assertIn(desktop.ACCELS_BEGIN, real.read_text())
        desktop.set_option("shortcuts", False)
        self.assertTrue(desktop.ACCELS_FILE.is_symlink())
        self.assertEqual(real.read_text(), "")

    @unittest.skipUnless(desktop.Gio and shutil.which("glib-compile-schemas"), "needs PyGObject and the schema compiler")
    def test_an_invalid_custom_shortcut_path_does_not_break_reading_the_keys(self):
        schemas = Path(tempfile.mkdtemp())  # a minimal copy of GNOME's media-keys schemas: the sandbox may have none
        self.addCleanup(shutil.rmtree, schemas)
        (schemas / "t.gschema.xml").write_text("""<schemalist>
<schema id="org.gnome.settings-daemon.plugins.media-keys" path="/m/"><key name="custom-keybindings" type="as"><default>[]</default></key></schema>
<schema id="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"><key name="binding" type="s"><default>''</default></key></schema>
</schemalist>""")
        subprocess.run(["glib-compile-schemas", str(schemas)], check=True)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import desktop; from gi.repository import Gio\n"
                "Gio.Settings.new('org.gnome.settings-daemon.plugins.media-keys').set_strv('custom-keybindings', ['/no/trailing/slash', '/ok/custom0/'])\n"
                "Gio.Settings.new_with_path('org.gnome.settings-daemon.plugins.media-keys.custom-keybinding', '/ok/custom0/').set_string('binding', '<Control>j')\n"
                "print(desktop.accel_key('<Control>j') in desktop.gnome_shortcuts())")
        env = {**os.environ, "GSETTINGS_BACKEND": "memory", "GSETTINGS_SCHEMA_DIR": str(schemas)}
        done = subprocess.run([sys.executable, "-c", code, str(SRC)], env=env, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "True"), done.stderr[-400:])

    @unittest.skipUnless(desktop.Gio and desktop.Gio.SettingsSchemaSource.get_default().lookup("org.gnome.desktop.wm.keybindings", True), "no GNOME schemas")
    def test_gnome_shortcuts_are_found(self):
        self.assertIn(desktop.accel_key("<Alt>F4"), desktop.gnome_shortcuts())  # closing a window

    def test_stale_entries_go_whatever_their_name_but_foreign_files_stay(self):
        desktop.SCRIPTS_DIR.mkdir()
        old = desktop.SCRIPTS_DIR / "TrustCopy: Old translation"
        old.write_text(desktop.script_text("copy"))
        mine = desktop.SCRIPTS_DIR / "TrustCopy: my own script"
        mine.write_text("#!/bin/sh\n")
        (desktop.SCRIPTS_DIR / "TrustCopy: my folder").mkdir()  # no reason to stop
        desktop.set_option("menu", "folder")
        folder = desktop.SCRIPTS_DIR / "TrustCopy"
        (folder / "Renamed entry").write_text(desktop.script_text("copy"))  # ours, named by an older translation
        (folder / "Not ours").write_text("#!/bin/sh\n")
        (folder / "My check").write_text(f'#!/bin/sh\n{desktop.LAUNCHER} copy -- "$@" >> /tmp/log\n')  # calls us, still not ours
        desktop.install_scripts()
        self.assertFalse(old.exists())
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Copy to…", "Move to…", "My check", "Not ours", "Paste from clipboard"])
        desktop.set_option("menu", "scripts")  # the folder holds foreign files, so it stays
        self.assertTrue((folder / "Not ours").exists() and mine.exists())
        entry = desktop.menu_entries()[0]  # the user's own script in place of an entry
        entry.unlink()
        entry.symlink_to(mine)
        self.assertIsNone(desktop.install_scripts())
        self.assertEqual((entry.is_symlink(), mine.read_text()), (True, "#!/bin/sh\n"))

    def test_entries_are_recognised_whichever_launcher_wrote_them(self):
        entry = desktop.SCRIPTS_DIR / "entry"
        desktop.SCRIPTS_DIR.mkdir()
        with mock.patch.object(desktop, "LAUNCHER", Path("/tmp/it's here/trustcopy")):  # a checkout run, an apostrophe in the path
            entry.write_text(desktop.script_text("copy"))
        self.assertTrue(desktop._ours(entry))
        self.assertFalse(desktop._ours(desktop.SCRIPTS_DIR))  # a folder
        entry.write_bytes(b"\xff\xfe\x00binary")
        self.assertFalse(desktop._ours(entry))
        entry.unlink()
        os.mkfifo(entry)  # open() would block on it for ever
        self.assertFalse(desktop._ours(entry))

    def test_entries_run_the_installed_launcher_not_the_process_that_wrote_them(self):
        desktop.install_scripts()
        for script in desktop.menu_entries():
            self.assertIn(str(desktop.LAUNCHER), script.read_text())
        self.assertEqual(desktop.LAUNCHER, Path.home() / ".local/bin/trustcopy")


class FakeGio:
    """Stands in for Gio and GLib in core: records what a file manager's restart does and keeps its callbacks."""

    class Error(Exception):
        message = "cannot run nautilus"

    SOURCE_REMOVE = False

    def __init__(self, fail_quit=False, fail_open=False):
        self.events, self.runs, self.timers, self.vanished, self.watches = [], [], [], {}, 0
        self.fail_quit, self.fail_open = fail_quit, fail_open
        self.Subprocess = types.SimpleNamespace(new=self.run)
        self.SubprocessFlags = types.SimpleNamespace(NONE=0)
        self.BusType = types.SimpleNamespace(SESSION=1)
        self.BusNameWatcherFlags = types.SimpleNamespace(NONE=0)

    def run(self, argv, flags):
        quit = argv[1] == "-q"
        if self.fail_quit if quit else self.fail_open:
            raise self.Error()
        self.events.append("quit" if quit else "open")
        self.runs.append(argv)

    def bus_watch_name(self, bus, name, flags, appeared, vanished):
        self.vanished[name] = vanished
        self.events.append("watch")
        self.watches += 1  # every watch gets its own id, as in GLib
        return self.watches

    def bus_unwatch_name(self, watch):
        self.events.append("unwatch")

    def timeout_add_seconds(self, seconds, function, *args):
        self.timers.append((function, args))


@unittest.skipUnless(desktop.Gio, "needs PyGObject")
class FilesRunning(unittest.TestCase):
    def says(self, owners=(), programs=("nautilus", "nemo", "caja"), fail=False):
        bus = mock.Mock()
        bus.call_sync.side_effect = lambda *args: desktop.GLib.Variant("(b)", (args[4].unpack()[0] in owners,))
        if fail:  # the bus cannot be reached
            bus.call_sync.side_effect = desktop.GLib.Error("no bus")
        with mock.patch.object(desktop.Gio, "bus_get_sync", return_value=bus):
            return desktop.files_running(list(programs))

    def test_the_restart_is_only_offered_to_the_file_managers_that_run(self):
        self.assertEqual(self.says({"org.gnome.Nautilus"}), ["nautilus"])
        self.assertEqual(self.says({"org.Nemo", "org.mate.Caja"}), ["nemo", "caja"])  # a Nemo user gets no Nautilus opened
        self.assertEqual(self.says(), [])
        self.assertEqual(self.says({"org.Nemo"}, ["nautilus"]), [])  # only the ones whose setup changed
        self.assertEqual(self.says(fail=True), ["nautilus"])  # no answer: ask for Files as before, never for a fork


class FakeApp:
    def __init__(self):
        self.holds = self.releases = 0

    def hold(self):
        self.holds += 1

    def release(self):
        self.releases += 1


class RestartFiles(unittest.TestCase):
    def setUp(self):
        self.bus, self.app, self.toasts = FakeGio(), FakeApp(), []
        for name in ("Gio", "GLib"):
            patcher = mock.patch.object(desktop, name, self.bus)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(desktop.waits.clear)

    def restart(self, programs=("nautilus",)):
        desktop.restart_files(self.app, self.toasts.append, list(programs))

    def fire_timer(self, n=0):
        function, args = self.bus.timers[n]
        self.assertIs(function(*args), False)  # the timer must not repeat

    def files_quits(self, fm="nautilus"):
        name = desktop.FILE_MANAGERS[fm]
        self.bus.vanished[name](None, name)

    def balanced(self):
        self.assertEqual(self.app.holds, self.app.releases)
        self.assertEqual(desktop.waits, [])

    def test_files_quits_first_and_the_late_timer_does_nothing(self):
        self.restart()
        self.assertEqual((self.bus.events, self.app.holds, self.app.releases), (["quit", "watch"], 1, 0))
        self.files_quits()
        self.assertEqual(self.bus.events, ["quit", "watch", "unwatch", "open"])
        self.fire_timer()
        self.assertEqual((self.bus.events[-1], self.app.releases), ("open", 1))
        self.balanced()

    def test_the_timer_gives_up_first_and_a_late_answer_opens_nothing(self):
        self.restart()
        self.fire_timer()
        self.assertEqual(self.bus.events, ["quit", "watch", "unwatch"])
        self.files_quits()
        self.assertNotIn("open", self.bus.events)
        self.balanced()

    def test_a_second_request_waits_for_the_first(self):
        self.restart()
        self.restart()
        self.assertEqual((self.bus.events.count("quit"), self.app.holds), (1, 1))
        self.files_quits()
        self.balanced()

    def test_an_old_timer_does_not_end_a_newer_wait(self):
        self.restart()
        self.files_quits()
        self.restart()
        self.fire_timer(0)  # the timer of the first restart
        self.assertEqual(len(desktop.waits), 1)
        self.files_quits()
        self.assertEqual(self.bus.events.count("open"), 2)
        self.balanced()

    def test_each_fork_is_quit_and_opened_again_by_itself(self):
        self.restart(["nemo", "caja"])
        self.assertEqual((self.bus.runs, self.app.holds), ([["nemo", "-q"], ["caja", "-q"]], 2))
        self.files_quits("caja")
        self.assertEqual(self.bus.runs[2:], [["caja", os.path.expanduser("~")]])  # the program itself: Caja then draws the desktop again
        self.restart(["nemo"])  # Nemo is still on its way out
        self.files_quits("nemo")
        self.assertEqual(self.bus.runs[3:], [["nemo", os.path.expanduser("~")]])
        self.balanced()

    def test_nautilus_that_cannot_run_is_reported_and_nothing_is_held(self):
        self.bus.fail_quit = True
        self.restart()
        self.assertEqual((self.toasts, self.app.holds, self.bus.events), (["cannot run nautilus"], 0, []))
        self.balanced()

    def test_a_failing_reopen_is_reported_and_the_hold_is_released(self):
        self.bus.fail_open = True
        self.restart()
        self.files_quits()
        self.assertEqual(self.toasts, ["cannot run nautilus"])
        self.balanced()


class Translations(unittest.TestCase):
    def test_every_po_matches_the_strings_in_the_code(self):
        wanted = set()
        for path in SRC.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_", "N_", "_n")
                        and node.args and isinstance(node.args[0], ast.Constant)):
                    wanted.add(node.args[0].value)
        wanted.discard("translator-credits")  # empty until a translator puts a name in: then it shows under Credits
        for po in sorted(i18n.PO_DIR.glob("*.po")):
            catalog = i18n.load_po(po)
            have = set(catalog) - {"", "translator-credits"}  # "" is the header; the credits are filled in by translators only
            self.assertEqual(wanted - have, set(), f"missing in {po.name}")
            self.assertEqual(have - wanted, set(), f"unused in {po.name}")
            nplurals = int(re.search(r"nplurals=(\d+)", catalog[""]).group(1))
            for msgid, forms in catalog.items():
                if isinstance(forms, list):
                    self.assertEqual(len(forms), nplurals, f"{po.name}: wrong number of forms in {msgid!r}")
            self.assertIn(f"Project-Id-Version: TrustCopy {core.__version__}\n", catalog[""], po.name)
        self.assertIn(f'"Project-Id-Version: TrustCopy {core.__version__}\\n"', (i18n.PO_DIR / "trustcopy.pot").read_text())

    def test_template_has_a_msgstr_for_every_msgid(self):
        """msgmerge and Poedit's "Update from POT" stop on an entry without msgstr, so a translator could not start from the template."""
        waiting = None  # the msgid that still needs its msgstr
        for number, line in enumerate((i18n.PO_DIR / "trustcopy.pot").read_text().splitlines(), 1):
            if line.startswith("msgid "):
                self.assertIsNone(waiting, f"no msgstr for {waiting}")
                waiting = f"line {number}: {line}"
            elif line.startswith("msgstr"):
                waiting = None
        self.assertIsNone(waiting, f"no msgstr for {waiting}")

    def test_this_version_has_release_notes(self):
        """What's New in the About dialog shows core.RELEASE_NOTES of this version; a release without them would show none."""
        import xml.etree.ElementTree as ET
        notes = core.RELEASE_NOTES.get(core.__version__)
        self.assertTrue(notes, f"core.RELEASE_NOTES has no entry for {core.__version__}")
        tags = {e.tag for e in ET.fromstring("<t>" + notes + "</t>").iter()} - {"t"}
        self.assertLessEqual(tags, {"p", "ul", "ol", "li", "em", "code"}, "AppStream markup allows only these tags")

    def test_translations_with_markup_are_valid_and_mark_the_same_tags(self):
        """The clean-up dialog sets two words in bold (<b>): a broken tag in one language would show up as a blank text there."""
        import xml.etree.ElementTree as ET
        tags = lambda text: [e.tag for e in ET.fromstring("<t>" + text + "</t>").iter()][1:]
        for po in sorted(i18n.PO_DIR.glob("*.po")):
            for msgid, msgstr in i18n.load_po(po).items():
                if "<b>" in msgid and msgstr:
                    self.assertEqual(tags(msgid), tags(msgstr), f"{po.name}: {msgid[:40]!r}")

    def test_xgettext_sees_every_string(self):
        """xgettext skips f-strings: a _("...") inside one drops out of the template at the next refresh, and msgmerge then retires its translations."""
        for path in SRC.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.JoinedStr):
                    hidden = [c.args[0].value for c in ast.walk(node) if isinstance(c, ast.Call) and getattr(c.func, "id", "") in ("_", "N_", "_n")
                              and c.args and isinstance(c.args[0], ast.Constant)]
                    self.assertEqual(hidden, [], f"{path.name}: translated inside an f-string")

    def test_plural_forms_follow_the_language_rule(self):
        polish = {"": "Plural-Forms: nplurals=3; plural=(n==1 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2);\n",
                  "{n} file": ["{n} plik", "{n} pliki", "{n} plików"]}
        with mock.patch.object(i18n, "_catalog", lambda lang: polish):
            i18n._plural_rule.cache_clear()
            self.addCleanup(i18n._plural_rule.cache_clear)
            self.assertEqual([i18n._n("{n} file", "{n} files", n) for n in (1, 2, 5, 22, 25)],
                             ["{n} plik", "{n} pliki", "{n} plików", "{n} pliki", "{n} plików"])
        i18n.set_language("en")
        self.assertEqual((i18n._n("{n} file", "{n} files", 1), i18n._n("{n} file", "{n} files", 2)), ("{n} file", "{n} files"))
        i18n.set_language("de")
        self.addCleanup(i18n.set_language, "en")
        self.assertEqual(i18n._n("{n} file copied successfully", "{n} files copied successfully", 1), "{n} Datei erfolgreich kopiert")
        self.assertEqual(i18n._n("{n} file copied successfully", "{n} files copied successfully", 4), "{n} Dateien erfolgreich kopiert")

    def test_every_language_picks_a_form_for_every_number(self):
        self.addCleanup(i18n.set_language, "en")
        for lang in i18n.languages():
            i18n.set_language(lang)
            for n in range(0, 130):
                self.assertIn("{n}", i18n._n("{n} file skipped", "{n} files skipped", n), f"{lang} {n}")

    def test_placeholders_and_menu_titles(self):
        def fields(text):
            return sorted(re.findall(r"\{[^}]*\}", text))

        for po in sorted(i18n.PO_DIR.glob("*.po")):
            for msgid, msgstr in i18n.load_po(po).items():
                for form in msgstr if isinstance(msgstr, list) else [msgstr]:
                    if msgid:
                        self.assertEqual(fields(msgid), fields(form), f"{po.name}: placeholders differ in {msgid!r}")
        for lang in i18n.languages():
            for title in desktop.SCRIPT_ACTIONS.values():
                self.assertNotIn("/", i18n.translate(title, lang))  # a slash would split the file name


class InstallerTests(unittest.TestCase):
    def test_the_installer_fetches_the_release_it_belongs_to(self):
        text = (SRC.parent / "install.sh").read_text()
        self.assertEqual(re.search(r'^VERSION="([^"]+)"', text, re.M).group(1), core.__version__)
        self.assertNotIn("refs/heads", text)  # a branch moves on; a release tag does not
        # a tag can be moved too: the release workflow pins the commit in the copy it attaches, which must then fetch that commit
        self.assertEqual(len(re.findall(r'^COMMIT=""', text, re.M)), 1)
        self.assertIn("archive/${COMMIT:-refs/tags/v$VERSION}.tar.gz", text)
        self.assertIn('s/^COMMIT=\\"\\"/COMMIT=', (SRC.parent / ".github/workflows/release.yml").read_text())

    @unittest.skipIf(os.geteuid() == 0, "install.sh refuses root; tests/install_test.sh runs this as a user in CI")
    def test_install_and_purge_in_a_home_of_their_own(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k not in ("XDG_DATA_HOME", "XDG_CONFIG_HOME")} | {"HOME": home, "NO_COLOR": "1"}
            done = subprocess.run(["bash", str(SRC.parent / "install.sh")], env=env, capture_output=True, text=True)
            if "TrustCopy needs GTK" in done.stdout + done.stderr:
                self.skipTest("the installer stops without GTK 4 and libadwaita")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            app, launcher = Path(home, ".local/share/trustcopy"), Path(home, ".local/bin/trustcopy")
            self.assertEqual(subprocess.run([str(launcher), "--version"], env=env, capture_output=True, text=True).stdout.strip(), f"TrustCopy {core.__version__}")
            self.assertEqual(sorted(p.name for p in app.glob("*.py")), sorted(p.name for p in SRC.glob("*.py")))
            self.assertEqual(len(list(Path(home, ".local/share/nautilus/scripts").iterdir())), 3)
            Path(home, ".config/trustcopy").mkdir(parents=True)
            Path(home, ".config/trustcopy/settings.json").write_text("{}")
            done = subprocess.run(["bash", str(app / "install.sh"), "--purge"], env=env, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            left = sorted(str(p.relative_to(home)) for p in Path(home).rglob("*") if not p.is_dir())
            self.assertEqual(left, [x for x in left if x.endswith("mimeinfo.cache")])  # only what update-desktop-database writes


import locale as _c_locale  # noqa: E402
_locale = _c_locale.setlocale(_c_locale.LC_ALL)
try:  # needs PyGObject with GTK 4 and libadwaita, which the plain-Python CI job lacks
    import about_info  # noqa: E402
except (ImportError, ValueError):
    about_info = None
_c_locale.setlocale(_c_locale.LC_ALL, _locale)  # importing GTK sets the user's locale: other tests expect English error texts


@unittest.skipUnless(about_info, "needs PyGObject with GTK 4 and libadwaita")
class AboutInfoTests(unittest.TestCase):
    """about_info.py is the same file in TrustCopy, HashTally and NfoGlow: keep these tests the same too."""

    def installed(self, module, present=()):
        with mock.patch("os.path.exists", side_effect=lambda p: p in present), mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/home/u/.local/share"}):
            return about_info.how_installed(module, "app")

    def test_how_installed(self):
        self.assertEqual(self.installed("/app/share/app/ui.py", {"/.flatpak-info"}), "Flatpak")
        self.assertEqual(self.installed("/usr/share/app/ui.py", {"/var/lib/dpkg/info/app.list"}), ".deb")
        self.assertEqual(self.installed("/usr/share/app/ui.py"), "system package")  # an rpm or an AUR package, not ours
        self.assertEqual(self.installed("/usr/local/share/app/ui.py", {"/var/lib/dpkg/info/app.list"}), "/usr/local")
        self.assertEqual(self.installed("/home/u/.local/share/app/ui.py"), "install.sh")
        self.assertEqual(self.installed("/home/u/src/app/src/ui.py"), "source checkout")

    def test_debug_info_shows_the_language_settings_and_nothing_personal(self):
        env = {"LANGUAGE": "de:en", "LC_MESSAGES": "de_DE.UTF-8", "LANG": "en_US.UTF-8", "HOME": "/home/jane-doe"}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("LC_ALL", None)
            text = about_info.debug_info("App", "1.0", "/home/jane-doe/.local/share/app/ui.py", ["Extra: line"])
        self.assertIn("(LANGUAGE=de:en, LC_MESSAGES=de_DE.UTF-8, LANG=en_US.UTF-8)", text)
        self.assertIn("App 1.0 (", text)
        self.assertTrue(text.endswith("Extra: line\n"))
        self.assertNotIn("jane-doe", text)  # no paths, so no user name either

    def test_install_sh_behind_a_symlink(self):
        """A dotfiles setup links ~/.local/share/<app> elsewhere: it is still the install.sh copy."""
        with tempfile.TemporaryDirectory() as folder:
            real, share = os.path.join(folder, "dotfiles", "app"), os.path.join(folder, "share")
            os.makedirs(real)
            os.makedirs(share)
            os.symlink(real, os.path.join(share, "app"))
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": share}), mock.patch("os.path.exists", return_value=False):
                self.assertEqual(about_info.how_installed(os.path.join(real, "ui.py"), "app"), "install.sh")

    def test_fill_shows_whats_new_only_with_notes(self):
        dialog = mock.Mock()
        about_info.fill(dialog, "App", "1.0", __file__)
        dialog.set_debug_info.assert_called_once()
        dialog.set_debug_info_filename.assert_called_once_with("app-debug-info.txt")
        dialog.set_release_notes.assert_not_called()
        dialog.set_translator_credits.assert_not_called()  # English has no translator
        about_info.fill(dialog, "App", "1.0", __file__, "<p>New.</p>")
        dialog.set_release_notes_version.assert_called_once_with("1.0")
        dialog.set_release_notes.assert_called_once_with("<p>New.</p>")


if __name__ == "__main__":
    unittest.main()
