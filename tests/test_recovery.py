from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from knowledge_service.archive import RecoveryEngine
from knowledge_service.domain import NoteState
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import CommitUnknown, WriteFailure, _rename_noreplace, _write_all

from tests.fixtures import note, put
from tests.test_archive import NOTE_ID, POLICY, SOURCE, TARGET, fixture_archive, initialise


def crash_worker(root: Path, expected: str, point: str, pipe, action: str):
    service = fixture_archive(root)
    source, target = (TARGET, SOURCE) if action == "restore" else (SOURCE, TARGET)
    src = root / source
    dst = root / target
    sync = os.fsync
    unlink = os.unlink

    def stop(name: str) -> None:
        if point == name:
            pipe.send(name)
            signal.pause()

    def sync_hook(descriptor: int):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        sync(descriptor)
        if path.name.startswith(".pkams-write-"):
            stop("stage_file_synced")
        if path == dst.parent:
            stop("target_directory_synced" if dst.exists() else "staging_directory_synced")
        if path == root.parent.parent:
            stop("journal_parent_synced")
        if path.name.startswith(".intent-"):
            stop("intent_file_synced")
        if path.name.startswith(".pkams-recovery-"):
            if (path / "pending.json").exists() and not dst.exists():
                stop("intent_durable")
            if not (path / "pending.json").exists() and list(path.glob("completed-*.json")):
                stop("completion_durable")
        if path == src.parent and not src.exists():
            stop("source_directory_synced")

    def note_rename(parent, temporary, name):
        _rename_noreplace(parent, temporary, name)
        stop("target_published")

    def journal_rename(parent, temporary, name):
        _rename_noreplace(parent, temporary, name)
        stop("intent_published" if name == "pending.json" else "terminal_published")

    def unlink_hook(name, *, dir_fd=None):
        if name == src.name and dir_fd is not None and Path(os.readlink(f"/proc/self/fd/{dir_fd}")) == src.parent:
            stop("before_source_unlink")
            unlink(name, dir_fd=dir_fd)
            stop("source_unlinked")
        else:
            unlink(name, dir_fd=dir_fd)
            if name.startswith(".pkams-write-"):
                stop("cancel_stage_unlinked")

    with (
        patch("knowledge_service.journal.os.fsync", side_effect=sync_hook),
        patch("knowledge_service.write_storage.os.unlink", side_effect=unlink_hook),
        patch("knowledge_service.write_storage._rename_noreplace", side_effect=note_rename),
        patch("knowledge_service.journal._rename_noreplace", side_effect=journal_rename),
    ):
        if action == "recover":
            RecoveryEngine(service.repository, POLICY).recover()
        elif action == "restore":
            service.restore_note(source, expected, to=target)
        else:
            service.archive_note(source, expected)


def concurrent_worker(root: Path, expected: str, barrier, pipe, recover: bool):
    service = fixture_archive(root)
    try:
        barrier.wait(timeout=6)
        if recover:
            result = RecoveryEngine(service.repository, POLICY).recover()
            pipe.send(result.state)
        else:
            service.archive_note(SOURCE, expected)
            pipe.send("moved")
    except WriteFailure as error:
        pipe.send(error.code)
    finally:
        pipe.close()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.context = multiprocessing.get_context("fork")

    def _fixture(self) -> tuple[Path, bytes]:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return initialise(Path(temporary.name))

    def _child(self, target, args):
        process = self.context.Process(target=target, args=args)
        process.start()

        def cleanup():
            if process.is_alive():
                process.kill()
            process.join(5)
            process.close()

        self.addCleanup(cleanup)
        return process

    def _kill_at(self, root: Path, raw: bytes, point: str, *, action: str = "archive") -> None:
        receive, send = self.context.Pipe(duplex=False)
        process = self._child(crash_worker, (root, sha256(raw).hexdigest(), point, send, action))
        send.close()
        try:
            self.assertTrue(receive.poll(6), f"Child did not reach {point}")
            self.assertEqual(receive.recv(), point)
            process.kill()
            process.join(5)
            self.assertEqual(process.exitcode, -signal.SIGKILL)
        finally:
            receive.close()

    def _parallel(self, root: Path, raw: bytes, *, recover: bool) -> list[str]:
        barrier = self.context.Barrier(3)
        jobs = []
        for _ in range(2):
            receive, send = self.context.Pipe(duplex=False)
            child = self._child(concurrent_worker, (root, sha256(raw).hexdigest(), barrier, send, recover))
            send.close()
            self.addCleanup(receive.close)
            jobs.append((child, receive))
        barrier.wait(timeout=6)
        results = []
        for child, receive in jobs:
            self.assertTrue(receive.poll(6))
            results.append(receive.recv())
            child.join(5)
            self.assertEqual(child.exitcode, 0)
        return results

    def test_sigkill_at_each_publication_and_journal_boundary(self):
        matrix = {
            "stage_file_synced": "clean",
            "staging_directory_synced": "clean",
            "journal_parent_synced": "clean",
            "intent_file_synced": "clean",
            "intent_published": "cancel_pending",
            "intent_durable": "cancel_pending",
            "target_published": "complete_move",
            "target_directory_synced": "complete_move",
            "before_source_unlink": "complete_move",
            "source_unlinked": "finalize_move",
            "source_directory_synced": "finalize_move",
            "terminal_published": "clean",
            "completion_durable": "clean",
        }
        for point, status in matrix.items():
            with self.subTest(point=point):
                root, raw = self._fixture()
                self._kill_at(root, raw, point)
                repository = fixture_archive(root).repository
                engine = RecoveryEngine(repository, POLICY)
                source = root / SOURCE
                target = root / TARGET
                self.assertEqual(engine.status().state, status)
                before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
                self.assertEqual(engine.recover(dry_run=True).state, status)
                self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})
                state = engine.recover().state
                if status == "cancel_pending" or (status == "clean" and point not in {"terminal_published", "completion_durable"}):
                    self.assertEqual(state, "cancelled" if status == "cancel_pending" else "clean")
                    self.assertEqual(source.read_bytes(), raw)
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(state, "clean" if status == "clean" else "completed")
                    self.assertFalse(source.exists())
                    snapshot = repository.read_snapshot(TARGET)
                    self.assertEqual((snapshot.state, snapshot.metadata.id), (NoteState.ARCHIVED, NOTE_ID))
                    self.assertEqual(target.read_bytes().split(b"\r\n---\r\n", 1)[1],
                                     raw.split(b"\r\n---\r\n", 1)[1])
                self.assertEqual(engine.recover().state, "clean")

    def test_recovery_itself_can_be_interrupted_and_repeated(self):
        for first, second, pending, outcome in (
            ("intent_durable", "cancel_stage_unlinked", "cancel_pending", "cancelled"),
            ("target_published", "source_unlinked", "finalize_move", "completed"),
        ):
            with self.subTest(second=second):
                root, raw = self._fixture()
                self._kill_at(root, raw, first)
                self._kill_at(root, raw, second, action="recover")
                engine = RecoveryEngine(fixture_archive(root).repository, POLICY)
                self.assertEqual(engine.status().state, pending)
                self.assertEqual(engine.recover().state, outcome)
                self.assertEqual(engine.recover().state, "clean")

    def test_restore_is_recoverable_after_publishing_active_copy(self):
        root, raw = self._fixture()
        archived = fixture_archive(root).archive_note(SOURCE, sha256(raw).hexdigest())
        self._kill_at(root, (root / archived.target).read_bytes(), "target_published", action="restore")
        repository = fixture_archive(root).repository
        engine = RecoveryEngine(repository, POLICY)
        self.assertEqual(engine.status().state, "complete_move")
        self.assertEqual(engine.recover().state, "completed")
        self.assertFalse((root / TARGET).exists())
        restored = repository.read_snapshot(SOURCE)
        self.assertEqual((restored.state, restored.metadata.status, restored.metadata.id),
                         (NoteState.REGISTERED, "evaluating", NOTE_ID))

    def test_pending_blocks_old_and_new_mutations_and_simultaneous_recovery_is_idempotent(self):
        root, raw = self._fixture()
        self._kill_at(root, raw, "target_published")
        service = fixture_archive(root)
        writer = NoteWriter(service.repository, POLICY)
        for attempt in (
            lambda: writer.create_note("01_ideas/Blocked.md", kind="idea", title="Blocked"),
            lambda: writer.patch_note(SOURCE, sha256(raw).hexdigest(), {"title": "Blocked"}),
            lambda: writer.register_note(SOURCE, sha256(raw).hexdigest()),
            lambda: service.archive_note(SOURCE, sha256(raw).hexdigest()),
        ):
            with self.assertRaises(WriteFailure) as failure:
                attempt()
            self.assertEqual(failure.exception.code, "recovery_required")
        self.assertCountEqual(self._parallel(root, raw, recover=True), ["completed", "clean"])
        self.assertFalse((root / SOURCE).exists())
        self.assertTrue((root / TARGET).exists())
        self.assertTrue(writer.create_note("01_ideas/Unblocked.md", kind="idea", title="Unblocked").changed)

    def test_two_concurrent_moves_do_not_duplicate_the_note(self):
        root, raw = self._fixture()
        self.assertCountEqual(self._parallel(root, raw, recover=False), ["moved", "not_found"])
        self.assertFalse((root / SOURCE).exists())
        self.assertTrue((root / TARGET).exists())

    def test_unowned_identical_destination_is_not_treated_as_ours(self):
        root, raw = self._fixture()
        self._kill_at(root, raw, "intent_durable")
        staged = next((root / TARGET).parent.glob(".pkams-write-*.tmp"))
        destination = put(root, TARGET, staged.read_bytes())
        engine = RecoveryEngine(fixture_archive(root).repository, POLICY)
        for check in (engine.status, engine.recover, engine.recover):
            self.assertEqual(check().state, "manual_review")
        self.assertEqual(destination.read_bytes(), staged.read_bytes())
        self.assertEqual((root / SOURCE).read_bytes(), raw)
        self.assertTrue(staged.exists())

    def test_changed_source_or_new_backlink_blocks_recovery_and_preserves_both(self):
        for edited_source in (True, False):
            with self.subTest(edited_source=edited_source):
                root, raw = self._fixture()
                self._kill_at(root, raw, "target_published")
                current = b"outside editor changed the source" if edited_source else raw
                if edited_source:
                    put(root, SOURCE, current)
                else:
                    put(root, "01_ideas/New backlink.md", b"[[KnowLedgeVault/01_ideas/Example]]\n")
                target = (root / TARGET).read_bytes()
                engine = RecoveryEngine(fixture_archive(root).repository, POLICY)
                self.assertEqual(engine.recover().state, "manual_review")
                self.assertEqual((root / SOURCE).read_bytes(), current)
                self.assertEqual((root / TARGET).read_bytes(), target)

    def test_invalid_journal_is_not_ignored_and_blocks_writes(self):
        root, raw = self._fixture()
        self._kill_at(root, raw, "target_published")
        pending = next(root.parent.parent.glob(".pkams-recovery-*/pending.json"))
        record = json.loads(pending.read_bytes())
        record["intent"]["source"] = "01_ideas/Foreign.md"
        pending.write_text(json.dumps(record))
        service = fixture_archive(root)
        engine = RecoveryEngine(service.repository, POLICY)
        self.assertEqual(engine.status().state, "manual_review")
        self.assertEqual(engine.recover().state, "manual_review")
        with self.assertRaises(WriteFailure) as failure:
            NoteWriter(service.repository, POLICY).create_note("01_ideas/Test.md", kind="idea", title="Blocked")
        self.assertEqual(failure.exception.code, "recovery_journal_invalid")
        self.assertEqual((root / SOURCE).read_bytes(), raw)
        self.assertTrue((root / TARGET).exists())

    def test_journal_staging_corruption_never_publishes_destination(self):
        root, raw = self._fixture()

        def corrupt_intent(fd, data):
            _write_all(fd, b"!" + data[1:])

        service = fixture_archive(root)
        with patch("knowledge_service.journal._write_all", side_effect=corrupt_intent):
            with self.assertRaises(CommitUnknown) as uncertainty:
                service.archive_note(SOURCE, sha256(raw).hexdigest())
        self.assertIsNotNone(uncertainty.exception.operation_id)
        self.assertEqual((root / SOURCE).read_bytes(), raw)
        self.assertFalse((root / TARGET).exists())
        self.assertEqual(RecoveryEngine(service.repository).status().state, "clean")

    def test_source_replaced_with_identical_bytes_is_retained(self):
        root, raw = self._fixture()
        self._kill_at(root, raw, "target_published")
        replacement = put(root, "01_ideas/replacement.tmp", raw)
        os.replace(replacement, root / SOURCE)
        engine = RecoveryEngine(fixture_archive(root).repository, POLICY)
        self.assertEqual(engine.recover().state, "manual_review")
        self.assertEqual((root / SOURCE).read_bytes(), raw)
        self.assertTrue((root / TARGET).exists())


if __name__ == "__main__":
    unittest.main()
