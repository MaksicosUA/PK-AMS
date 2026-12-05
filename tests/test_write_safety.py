from datetime import date
import errno
from hashlib import sha256
import multiprocessing
import os
from pathlib import Path
import signal
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from knowledge_service.config import VaultConfig
from knowledge_service.repository import MarkdownRepository, STAGING_PREFIX
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import CommitUnknown, WriteFailure, WritePolicy, _rename_noreplace

from tests.fixtures import note, put


PATH = "01_ideas/Concurrent.md"


def make_writer(root: Path, *, timeout: float = 2) -> NoteWriter:
    repo = MarkdownRepository(VaultConfig(root, root.parent))
    return NoteWriter(repo, WritePolicy(True, True, timeout), today=lambda: date(2026, 1, 3))


def concurrent_worker(root, barrier, pipe, title, revision):
    writer = make_writer(root)
    barrier.wait(timeout=5)
    try:
        if revision is None:
            result = writer.create_note(PATH, kind="idea", title=title)
        else:
            result = writer.patch_note(PATH, revision, {"title": title})
    except WriteFailure as error:
        pipe.send((error.code, error.current_revision))
    else:
        pipe.send(("saved", result.revision))
    finally:
        pipe.close()


def lock_holder(root, ready, release):
    with make_writer(root).storage.session():
        ready.set()
        release.wait(5)


def interrupted_worker(root, revision, pipe, stage):
    original = os.fsync

    def stop_here(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if (stage == "published") == directory:
            if not directory:
                original(fd)
            pipe.send(stage)
            signal.pause()
        original(fd)

    with patch("knowledge_service.write_storage.os.fsync", side_effect=stop_here):
        make_writer(root).patch_note(PATH, revision, {"title": "After interruption"})


class WriteSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "KnowLedgeVault"
        self.folder = self.root / "01_ideas"
        self.folder.mkdir(parents=True)
        self.writer = make_writer(self.root)
        self.context = multiprocessing.get_context("fork")

    def _start(self, target, args):
        process = self.context.Process(target=target, args=args)
        process.start()

        def cleanup():
            if process.is_alive():
                process.kill()
            process.join(5)
            process.close()

        self.addCleanup(cleanup)
        return process

    def _parallel(self, revision):
        barrier = self.context.Barrier(3)
        children = []
        for title in ("First", "Second"):
            receive, send = self.context.Pipe(duplex=False)
            self.addCleanup(receive.close)
            child = self._start(concurrent_worker, (self.root, barrier, send, title, revision))
            send.close()
            children.append((child, receive))
        barrier.wait(timeout=5)
        result = []
        for child, receive in children:
            self.assertTrue(receive.poll(5), "Worker did not return within the deadline")
            result.append(receive.recv())
            child.join(5)
            self.assertEqual(child.exitcode, 0)
        return result

    def test_parallel_creates_publish_exactly_once(self):
        result = self._parallel(None)
        self.assertCountEqual([code for code, _ in result], ["saved", "already_exists"])
        saved = next(revision for code, revision in result if code == "saved")
        actual = self.writer.repository.read_snapshot(PATH)
        self.assertEqual(actual.revision, saved)
        self.assertIn(actual.metadata.title, {"First", "Second"})
        self.assertEqual((self.root / PATH).stat().st_nlink, 1)
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])

    def test_parallel_patches_with_one_revision_report_one_conflict(self):
        original = note()
        put(self.root, PATH, original)
        result = self._parallel(sha256(original).hexdigest())
        self.assertCountEqual([code for code, _ in result], ["saved", "revision_conflict"])
        self.assertEqual({revision for _, revision in result}, {self.writer.repository.read_snapshot(PATH).revision})

    def test_waiter_times_out_under_interprocess_lock_then_can_retry(self):
        ready = self.context.Event()
        release = self.context.Event()
        holder = self._start(lock_holder, (self.root, ready, release))
        try:
            self.assertTrue(ready.wait(5))
            with self.assertRaises(WriteFailure) as failure:
                make_writer(self.root, timeout=0.05).create_note(PATH, kind="idea", title="Blocked")
            self.assertEqual(failure.exception.code, "lock_timeout")
            self.assertFalse((self.root / PATH).exists())
        finally:
            release.set()
        holder.join(5)
        self.assertEqual(holder.exitcode, 0)
        self.assertTrue(self.writer.create_note(PATH, kind="idea", title="After lock").changed)

    def test_existing_file_created_just_before_publication_is_never_overwritten(self):
        def competitor(parent, src, dst):
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(b"competing writer")
            _rename_noreplace(parent, src, dst)

        with patch("knowledge_service.write_storage._rename_noreplace", side_effect=competitor):
            with self.assertRaises(WriteFailure) as failure:
                self.writer.create_note(PATH, kind="idea", title="Attempt")
        self.assertEqual(failure.exception.code, "already_exists")
        self.assertEqual((self.root / PATH).read_bytes(), b"competing writer")
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])

    @unittest.skipIf(os.geteuid() == 0, "root bypasses the test directory's permission bits")
    def test_permission_denied_preserves_existing_bytes(self):
        original = note()
        destination = put(self.root, PATH, original)
        self.folder.chmod(0o555)
        try:
            with self.assertRaises(WriteFailure) as failure:
                self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Attempt"})
            self.assertEqual(failure.exception.code, "permission_denied")
            self.assertEqual(destination.read_bytes(), original)
        finally:
            self.folder.chmod(0o755)

    def test_disk_full_after_partial_staging_leaves_source_and_removes_temp(self):
        original = note()
        destination = put(self.root, PATH, original)
        write = os.write

        def partial_then_full(descriptor, data):
            if not os.fstat(descriptor).st_size:
                return write(descriptor, data[:9])
            raise OSError(errno.ENOSPC, "simulated full disk")

        with patch("knowledge_service.write_storage.os.write", side_effect=partial_then_full):
            with self.assertRaises(WriteFailure) as failure:
                self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Attempt"})
        self.assertEqual(failure.exception.code, "no_space")
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])

    def test_staging_content_mismatch_is_detected_before_publication(self):
        original = note()
        destination = put(self.root, PATH, original)
        write = os.write

        def corrupted_write(fd, data):
            damaged = b"!" + bytes(data)[1:]
            return write(fd, damaged)

        with patch("knowledge_service.write_storage.os.write", side_effect=corrupted_write):
            with self.assertRaises(WriteFailure) as failure:
                self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Attempt"})
        self.assertEqual(failure.exception.code, "staging_integrity")
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])

    def test_dry_run_storage_session_cannot_publish_even_when_write_mode_is_enabled(self):
        with self.writer.storage.session(dry_run=True) as session:
            with self.assertRaises(WriteFailure) as failure:
                session.publish(PATH, note())
            self.assertEqual(failure.exception.code, "read_only")
        self.assertFalse((self.root / PATH).exists())

    def test_external_change_before_publication_is_observed_and_preserved(self):
        initial = note()
        latest = note(title="Independent edit")
        destination = put(self.root, PATH, initial)
        fsync = os.fsync

        def external_edit(fd):
            fsync(fd)
            if stat.S_ISREG(os.fstat(fd).st_mode):
                destination.write_bytes(latest)

        with patch("knowledge_service.write_storage.os.fsync", side_effect=external_edit):
            with self.assertRaises(WriteFailure) as failure:
                self.writer.patch_note(PATH, sha256(initial).hexdigest(), {"title": "Attempt"})
        self.assertEqual(failure.exception.code, "revision_conflict")
        self.assertEqual(destination.read_bytes(), latest)

    def test_directory_fsync_failure_after_publish_is_commit_unknown(self):
        fsync = os.fsync

        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "directory fsync failure")
            fsync(fd)

        with patch("knowledge_service.write_storage.os.fsync", side_effect=fail_directory):
            with self.assertRaises(CommitUnknown) as failure:
                self.writer.create_note(PATH, kind="idea", title="Published")
        actual = self.writer.repository.read_snapshot(PATH)
        self.assertEqual(failure.exception.candidate_revision, actual.revision)
        self.assertEqual(actual.metadata.title, "Published")
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])

    def test_error_returned_after_rename_is_also_commit_unknown(self):
        original = note()
        put(self.root, PATH, original)
        replace = os.replace

        def publish_then_error(*args, **kwargs):
            replace(*args, **kwargs)
            raise OSError(errno.EIO, "simulated error at rename return boundary")

        with patch("knowledge_service.write_storage.os.replace", side_effect=publish_then_error):
            with self.assertRaises(CommitUnknown) as failure:
                self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Changed"})
        self.assertEqual(self.writer.repository.read_snapshot(PATH).revision, failure.exception.candidate_revision)

    def _interrupt(self, stage):
        original = note()
        path = put(self.root, PATH, original)
        receive, send = self.context.Pipe(duplex=False)
        self.addCleanup(receive.close)
        child = self._start(interrupted_worker, (self.root, sha256(original).hexdigest(), send, stage))
        send.close()
        self.assertTrue(receive.poll(5), "Child did not reach the injected interruption point")
        self.assertEqual(receive.recv(), stage)
        child.kill()
        child.join(5)
        self.assertEqual(child.exitcode, -signal.SIGKILL)
        return original, path

    def test_sigkill_before_publication_preserves_original_and_releases_lock(self):
        original, path = self._interrupt("staged")
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("staged_write_file", {issue.code for issue in self.writer.repository.inventory().diagnostics})
        result = self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Safe retry"})
        self.assertEqual(self.writer.repository.read_snapshot(PATH).revision, result.revision)

    def test_sigkill_after_publication_exposes_only_a_complete_replacement(self):
        original, path = self._interrupt("published")
        self.assertNotEqual(path.read_bytes(), original)
        self.assertEqual(self.writer.repository.read_snapshot(PATH).metadata.title, "After interruption")
        self.assertEqual(list(self.folder.glob(f"{STAGING_PREFIX}*")), [])
        self.assertEqual(path.stat().st_nlink, 1)


if __name__ == "__main__":
    unittest.main()
