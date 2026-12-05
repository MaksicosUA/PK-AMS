from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from knowledge_service.archive import ArchiveService, RecoveryEngine
from knowledge_service.config import VaultConfig
from knowledge_service.domain import ARCHIVE_FIELDS, NoteState
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.write_storage import WriteFailure, WritePolicy

from tests.fixtures import note, put


SOURCE = "01_ideas/Example.md"
TARGET = "09_archive/Example.md"
NOTE_ID = "12630cc5-dbd1-487d-83ef-3598be253618"
POLICY = WritePolicy(True, True)


def fixture_repository(root: Path) -> MarkdownRepository:
    return MarkdownRepository(VaultConfig(root, root.parent))


def fixture_archive(root: Path) -> ArchiveService:
    return ArchiveService(fixture_repository(root), POLICY, today=lambda: date(2026, 1, 3))


def initialise(base: Path) -> tuple[Path, bytes]:
    root = base / "Obsidian" / "KnowLedgeVault"
    original = b"\xef\xbb\xbf" + note(
        status="evaluating", note_id=NOTE_ID, extra="custom: {value: keep, ratio: 12} # keep this\n",
        body="# Title\n\nUnicode і пробіли  \n",
    ).replace(b"\n", b"\r\n")
    put(root, SOURCE, original).chmod(0o640)
    (root / "09_archive").mkdir()
    return root, original


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root, self.raw = initialise(self.base)
        self.archiver = fixture_archive(self.root)
        self.repository = self.archiver.repository
        self.expected = sha256(self.raw).hexdigest()

    def test_archive_restore_and_delete_preserve_identity_body_metadata_and_modes(self):
        move = self.archiver.archive_note(SOURCE, self.expected, reason="Approved")
        target = self.root / TARGET
        self.assertFalse((self.root / SOURCE).exists())
        archived = self.repository.read_snapshot(TARGET)
        self.assertEqual(archived.state, NoteState.ARCHIVED)
        self.assertEqual((archived.metadata.id, archived.metadata.type, archived.metadata.created),
                         (NOTE_ID, "idea", date(2026, 1, 1)))
        self.assertEqual(archived.metadata.archived_from_status, "evaluating")
        self.assertEqual(archived.metadata.archive_reason, "Approved")
        self.assertIn(b"# keep this", target.read_bytes())
        self.assertEqual(target.read_bytes().split(b"\r\n---\r\n", 1)[1],
                         self.raw.split(b"\r\n---\r\n", 1)[1])
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        result = self.archiver.restore_note(TARGET, move.revision, to=SOURCE)
        restored = self.repository.read_snapshot(SOURCE)
        self.assertFalse(target.exists())
        self.assertEqual((restored.metadata.status, restored.metadata.id), ("evaluating", NOTE_ID))
        self.assertFalse(restored.metadata.model_fields_set & ARCHIVE_FIELDS)
        self.assertEqual(restored.metadata.model_extra, {"custom": {"value": "keep", "ratio": 12}})
        self.assertEqual(restored.body, archived.body)
        deleted = self.archiver.delete_note(SOURCE, result.revision)
        self.assertEqual((deleted.target, deleted.note_id), (TARGET, NOTE_ID))
        self.assertEqual(self.repository.read_snapshot(TARGET).body, archived.body)
        folders = list(self.base.glob(".pkams-recovery-*"))
        self.assertEqual(len(folders), 1)
        self.assertEqual(folders[0].stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(list(folders[0].glob("completed-*.json"))), 3)
        self.assertEqual(RecoveryEngine(self.repository).status().state, "clean")

    def test_read_only_and_dry_run_have_no_side_effects(self):
        readonly = ArchiveService(self.repository)
        with self.assertRaises(WriteFailure) as failure:
            readonly.delete_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "read_only")
        result = readonly.archive_note(SOURCE, self.expected, dry_run=True)
        self.assertEqual((result.target, result.dry_run, result.operation_id), (TARGET, True, None))
        self.assertEqual((self.root / SOURCE).read_bytes(), self.raw)
        self.assertFalse((self.root / TARGET).exists())
        self.assertEqual(list(self.base.glob(".pkams-recovery-*")), [])

    def test_qualified_inbound_links_block_without_a_backlink_rewrite(self):
        raw = b"[[KnowLedgeVault/01_ideas/Example]]\n"
        backlink = put(self.root, "02_projects/Legacy.md", raw)
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "move_link_conflict")
        self.assertEqual(backlink.read_bytes(), raw)
        self.assertEqual((self.root / SOURCE).read_bytes(), self.raw)
        self.assertFalse((self.root / TARGET).exists())

    def test_stable_shortest_link_and_fragment_remain_resolved(self):
        raw = b"[[Example#Title]]\n"
        backlink = put(self.root, "02_projects/Legacy.md", raw)
        result = self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(result.target, TARGET)
        self.assertEqual(backlink.read_bytes(), raw)

    def test_outgoing_relative_target_change_is_blocked(self):
        put(self.root, "01_ideas/Peer.md", b"peer")
        raw = note(note_id=NOTE_ID, body="[peer](./Peer.md)\n")
        put(self.root, SOURCE, raw)
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, sha256(raw).hexdigest())
        self.assertEqual(failure.exception.code, "move_link_conflict")
        self.assertEqual((self.root / SOURCE).read_bytes(), raw)

    def test_reference_only_document_and_manual_html_are_considered(self):
        readme = put(self.root, "README.md", b"[note](01_ideas/Example.md)\n")
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "move_link_conflict")
        readme.write_bytes(b'<a href="01_ideas/Example.md">note</a>\n')
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "move_links_unknown")

    def test_target_collision_id_collision_and_stale_revision_block_before_journaling(self):
        alternate = put(self.root, "09_archive/example.md", b"existing data")
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "name_collision")
        self.assertEqual(alternate.read_bytes(), b"existing data")
        alternate.unlink()
        duplicate = put(self.root, "01_ideas/Duplicate.md", note(note_id=NOTE_ID))
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, self.expected)
        self.assertEqual(failure.exception.code, "duplicate_id")
        duplicate.unlink()
        with self.assertRaises(WriteFailure) as failure:
            self.archiver.archive_note(SOURCE, "0" * 64)
        self.assertEqual(failure.exception.code, "revision_conflict")
        self.assertEqual((self.root / SOURCE).read_bytes(), self.raw)
        self.assertEqual(list(self.base.glob(".pkams-recovery-*")), [])

    def test_restore_requires_correct_type_folder_and_safe_path(self):
        result = self.archiver.archive_note(SOURCE, self.expected)
        for path in ("../output.md", "02_projects/Wrong.md", ".git/hidden.md"):
            with self.subTest(path=path), self.assertRaises(ReadFailure):
                self.archiver.restore_note(TARGET, result.revision, to=path)
        (self.root / "01_ideas" / "Symlink").symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(WriteFailure):
            self.archiver.restore_note(TARGET, result.revision, to="01_ideas/Symlink/Outside.md")
        self.assertFalse((self.base / "Outside.md").exists())
        self.assertTrue((self.root / TARGET).exists())

    def test_draft_and_legacy_cannot_be_archived_or_deleted(self):
        for raw in (note(), b"# Legacy\n"):
            put(self.root, SOURCE, raw)
            with self.assertRaises(WriteFailure) as failure:
                self.archiver.delete_note(SOURCE, sha256(raw).hexdigest())
            self.assertEqual(failure.exception.code, "archive_state")
            self.assertEqual((self.root / SOURCE).read_bytes(), raw)

    def test_cli_dry_run_archive_status_restore_and_recover(self):
        cli = [sys.executable, "-m", "knowledge_service", "--vault-root", str(self.root),
               "--obsidian-root", str(self.root.parent), "--json"]

        def run(*args, code=0):
            result = subprocess.run(cli + list(args), capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout if code == 0 else result.stderr)

        arguments = ("archive", "--path", SOURCE, "--expected-revision", self.expected)
        self.assertEqual(run(*arguments, code=2)["error"], "read_only")
        self.assertTrue(run(*arguments, "--dry-run")["dry_run"])
        self.assertFalse((self.root / TARGET).exists())
        flags = ("--write", "--external-writers-stopped")
        archived = run(*flags, *arguments)
        self.assertEqual(archived["target"], TARGET)
        self.assertEqual(run("recovery-status")["state"], "clean")
        self.assertTrue(run("recover", "--dry-run")["dry_run"])
        restored = run(*flags, "restore", "--path", TARGET, "--to", SOURCE,
                       "--expected-revision", archived["revision"])
        self.assertEqual(restored["target"], SOURCE)


if __name__ == "__main__":
    unittest.main()
