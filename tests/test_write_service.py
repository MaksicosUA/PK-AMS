from collections.abc import Mapping
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from uuid import UUID

from knowledge_service.config import VaultConfig
from knowledge_service.domain import NoteState
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import WriteFailure, WritePolicy

from tests.fixtures import note, put


PATH = "01_ideas/Example.md"


class _ShiftingMapping(Mapping):
    def __init__(self):
        self.iterations = 0

    def __getitem__(self, key):
        return {"tags": ["a"], "id": "forged-id"}[key]

    def __iter__(self):
        self.iterations += 1
        return iter(["tags"] if self.iterations == 1 else ["id"])

    def __len__(self):
        return 1


class _AliasKey(str):
    def __eq__(self, other):
        return other == "tags" or str.__eq__(self, other)

    def __hash__(self):
        return hash("tags")


class WriteServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        obsidian = Path(temporary.name)
        self.root = obsidian / "KnowLedgeVault"
        (self.root / "01_ideas").mkdir(parents=True)
        self.repo = MarkdownRepository(VaultConfig(self.root, obsidian))
        self.writer = NoteWriter(
            self.repo, WritePolicy(enabled=True, external_writers_stopped=True), today=lambda: date(2026, 1, 3),
        )

    def test_dry_run_and_read_only_have_no_side_effects(self):
        writer = NoteWriter(self.repo)
        with self.assertRaises(WriteFailure) as failed:
            writer.create_note(PATH, kind="idea", title="Example")
        self.assertEqual(failed.exception.code, "read_only")
        with self.assertRaises(WriteFailure) as failed:
            NoteWriter(self.repo, WritePolicy(enabled=True)).create_note(PATH, kind="idea", title="Example")
        self.assertEqual(failed.exception.code, "external_writers")
        result = writer.create_note(PATH, kind="idea", title="Example", dry_run=True)
        self.assertTrue(result.dry_run and result.changed)
        self.assertEqual(list((self.root / "01_ideas").iterdir()), [])
        existing = put(self.root, PATH, note())
        previous = self.repo.read_snapshot(PATH).revision
        with self.assertRaises(WriteFailure):
            writer.patch_note(PATH, previous, {"title": "Changed"})
        with self.assertRaises(WriteFailure):
            writer.replace_body(PATH, previous, "body")
        with self.assertRaises(WriteFailure):
            writer.register_note(PATH, previous)
        self.assertEqual(existing.read_bytes(), note())

    def test_create_and_patch_enforce_revisions_and_immutable_fields(self):
        created = self.writer.create_note(PATH, kind="idea", title="Initial")
        result = self.writer.patch_note(PATH, created.revision, {"title": "Changed"})
        self.assertNotEqual(created.revision, result.revision)
        with self.assertRaises(WriteFailure) as failed:
            self.writer.replace_body(PATH, created.revision, "stale")
        self.assertEqual(failed.exception.code, "revision_conflict")
        self.assertEqual(failed.exception.current_revision, result.revision)
        current = (self.root / PATH).read_bytes()
        for change in ({"id": "new"}, {"schema_version": "2.0"}, {"type": "task"}, {"created": "2026-01-01"},
                       {"updated": "2026-01-01"}, {"status": "archived"}, {"unknown": 1}):
            with self.subTest(change=change), self.assertRaises(WriteFailure):
                self.writer.patch_note(PATH, result.revision, change)
        self.assertEqual((self.root / PATH).read_bytes(), current)

    def test_preserves_body_comments_unknown_fields_and_permissions(self):
        original = b"\xef\xbb\xbf" + note(
            note_id="existing-id", extra="custom: {label: preserve, score: 1}  # retained\n",
            body="Текст з пробілом  \n\nlast\n",
        ).replace(b"\n", b"\r\n")
        destination = put(self.root, PATH, original)
        destination.chmod(0o640)
        result = self.writer.patch_note(PATH, sha256(original).hexdigest(), {"title": "Changed", "tags": ["one"]})
        updated = destination.read_bytes()
        self.assertTrue(updated.startswith(b"\xef\xbb\xbf---\r\n"))
        self.assertIn(b"# retained", updated)
        self.assertEqual(updated.split(b"\r\n---\r\n", 1)[1], original.split(b"\r\n---\r\n", 1)[1])
        self.assertEqual(destination.stat().st_mode & 0o777, 0o640)
        read = self.repo.read_snapshot(PATH)
        self.assertEqual(read.metadata.model_extra, {"custom": {"label": "preserve", "score": 1}})
        self.assertEqual((read.metadata.id, read.metadata.created), ("existing-id", date(2026, 1, 1)))
        self.assertEqual(read.metadata.updated, date(2026, 1, 3))
        body = "Нове тіло\n\n# end"
        replaced = self.writer.replace_body(PATH, result.revision, body)
        self.assertEqual(self.repo.read_snapshot(PATH).body, body)
        self.assertEqual(self.repo.read_snapshot(PATH).revision, replaced.revision)

    def test_repeated_registration_is_idempotent_with_a_fresh_revision(self):
        created = self.writer.create_note(PATH, kind="idea", title="Draft")
        updated = self.writer.register_note(PATH, created.revision)
        self.assertEqual(UUID(updated.note_id).version, 4)
        self.assertEqual(self.repo.read_snapshot(PATH).state, NoteState.REGISTERED)
        with self.assertRaises(WriteFailure) as failed:
            self.writer.register_note(PATH, created.revision)
        self.assertEqual(failed.exception.code, "revision_conflict")
        fresh = self.writer.register_note(PATH, updated.revision)
        self.assertEqual((fresh.note_id, fresh.revision, fresh.changed), (updated.note_id, updated.revision, False))

    def test_registration_checks_ids_in_archive_and_retries_a_collision(self):
        occupied = UUID("00000000-0000-4000-8000-000000000001")
        free = UUID("00000000-0000-4000-8000-000000000002")
        put(self.root, "09_archive/Occupied.md", note(
            note_id=str(occupied), status="archived",
            extra='archived_on: "2026-01-02"\narchived_from_status: new\n',
        ))
        old = self.writer.create_note(PATH, kind="idea", title="Draft")
        candidates = iter((occupied, free))
        writer = NoteWriter(self.repo, self.writer.storage.policy, today=self.writer.today,
                            new_uuid=lambda: next(candidates))
        registered = writer.register_note(PATH, old.revision)
        self.assertEqual(registered.note_id, str(free))
        put(self.root, "01_ideas/Duplicate.md", note(note_id=str(free)))
        with self.assertRaises(WriteFailure) as failed:
            writer.register_note(PATH, registered.revision)
        self.assertEqual(failed.exception.code, "duplicate_id")
        self.assertEqual(self.repo.read_snapshot(PATH).revision, registered.revision)

    def test_registered_create_and_preview_differ_only_by_publication_and_id_reservation(self):
        before = self.writer.create_note(PATH, kind="idea", title="Preview", register=True, dry_run=True)
        self.assertEqual(UUID(before.note_id).version, 4)
        self.assertFalse((self.root / PATH).exists())
        saved = self.writer.create_note(PATH, kind="idea", title="Preview", register=True)
        self.assertNotEqual(before.note_id, saved.note_id)
        self.assertEqual(self.repo.read_snapshot(PATH).metadata.id, saved.note_id)

    def test_unknown_ids_in_invalid_notes_block_registration(self):
        created = self.writer.create_note(PATH, kind="idea", title="Draft")
        untouched = (self.root / PATH).read_bytes()
        put(self.root, "01_ideas/Broken.md", b"---\nid: [\n---\n")
        with self.assertRaises(WriteFailure) as failed:
            self.writer.register_note(PATH, created.revision)
        self.assertEqual(failed.exception.code, "id_inventory_unknown")
        self.assertEqual((self.root / PATH).read_bytes(), untouched)

    def test_old_broken_links_remain_and_new_wrong_targets_are_rejected(self):
        initial = note().replace(b"projects: []", b'projects: ["[[KnowLedgeVault/02_projects/Missing]]"]')
        existing = put(self.root, PATH, initial)
        patched = self.writer.patch_note(PATH, sha256(initial).hexdigest(), {"title": "Updated"})
        self.assertIn(b"Missing", existing.read_bytes())
        unchanged = existing.read_bytes()
        put(self.root, "01_ideas/Not project.md", note())
        with self.assertRaises(WriteFailure) as failed:
            self.writer.patch_note(PATH, patched.revision, {
                "projects": ["[[KnowLedgeVault/02_projects/Missing]]", "[[KnowLedgeVault/01_ideas/Not project]]"],
            })
        self.assertEqual(failed.exception.code, "wrong_target_type")
        self.assertEqual(existing.read_bytes(), unchanged)

    def test_blocks_legacy_archive_symlinks_and_hardlinks(self):
        original = note()
        outside = put(self.root.parent, "Outside.md", original)
        folder = self.root / "01_ideas"
        (folder / "path-link").symlink_to(self.root.parent, target_is_directory=True)
        (folder / "leaf-link.md").symlink_to(outside)
        os.link(outside, folder / "hard.md")
        archived = "09_archive/Archived.md"
        put(self.root, archived, note(note_id="archived", status="archived",
                                     extra='archived_on: "2026-01-02"\narchived_from_status: new\n'))
        legacy = put(self.root, PATH, b"legacy")
        for path in ("../Outside.md", "01_ideas/path-link/Outside.md", "01_ideas/leaf-link.md",
                     "01_ideas/hard.md", archived, "README.md", "templates/idea.md", "01_ideas/double.md.md"):
            with self.subTest(path=path), self.assertRaises(ReadFailure) as failed:
                self.writer.replace_body(path, sha256(original).hexdigest(), "other")
            self.assertIn(failed.exception.code, {"unsafe_path", "symbolic_link", "hard_link", "write_scope"})
        with self.assertRaises(WriteFailure) as failed:
            self.writer.patch_note(PATH, sha256(b"legacy").hexdigest(), {"title": "Changed"})
        self.assertEqual(failed.exception.code, "write_state")
        self.assertEqual(legacy.read_bytes(), b"legacy")
        self.assertEqual(outside.read_bytes(), original)

    def test_noop_keeps_revision_and_older_clock_cannot_backdate(self):
        original = note()
        existing = put(self.root, PATH, original)
        revision = sha256(original).hexdigest()
        no_op = self.writer.patch_note(PATH, revision, {"title": "Synthetic note"})
        self.assertEqual((no_op.changed, no_op.revision), (False, revision))
        writer = NoteWriter(self.repo, self.writer.storage.policy, today=lambda: date(2025, 12, 31))
        with self.assertRaises(WriteFailure) as failure:
            writer.replace_body(PATH, revision, "other")
        self.assertEqual(failure.exception.code, "clock_date")
        self.assertEqual(existing.read_bytes(), original)

    def test_create_with_metadata_sets_fields(self):
        result = self.writer.create_note(PATH, kind="idea", title="Meta", metadata={
            "tags": ["a", "b"], "status": "evaluating", "priority": "high", "projects": []
        })
        self.assertTrue(result.changed)
        snap = self.repo.read_snapshot(PATH)
        self.assertEqual(snap.metadata.tags, ["a", "b"])
        self.assertEqual(snap.metadata.status, "evaluating")
        self.assertEqual(snap.metadata.priority, "high")

    def test_create_with_metadata_and_register(self):
        result = self.writer.create_note(PATH, kind="idea", title="RegMeta", register=True, metadata={"tags": ["x"]})
        self.assertTrue(result.note_id)
        snap = self.repo.read_snapshot(PATH)
        self.assertEqual(snap.metadata.tags, ["x"])

    def test_create_metadata_rejects_non_editable_keys(self):
        for meta in ({"id": "x"}, {"type": "task"}, {"created": "2026-01-01"}, {"updated": "2026-01-01"},
                     {"schema_version": "2.0"}, {"title": "X"}, {"author": "X"}, {"unknown": "x"}):
            with self.subTest(meta=meta):
                with self.assertRaises(WriteFailure) as failed:
                    self.writer.create_note(PATH, kind="idea", title="X", metadata=meta)
                self.assertEqual(failed.exception.code, "immutable_field")
                self.assertFalse((self.root / PATH).exists())

    def test_create_metadata_rejects_archived_status(self):
        with self.assertRaises(WriteFailure) as failed:
            self.writer.create_note(PATH, kind="idea", title="X", metadata={"status": "archived"})
        self.assertEqual(failed.exception.code, "archive_out_of_scope")
        self.assertFalse((self.root / PATH).exists())

    def test_create_metadata_rejects_bad_values(self):
        for meta in ({"tags": 1}, {"tags": [1]}, {"tags": {"a": "b"}}):
            with self.subTest(meta=meta):
                with self.assertRaises(WriteFailure) as failed:
                    self.writer.create_note(PATH, kind="idea", title="X", metadata=meta)
                self.assertEqual(failed.exception.code, "invalid_input")
                self.assertFalse((self.root / PATH).exists())
        with self.assertRaises(WriteFailure) as failed:
            self.writer.create_note(PATH, kind="idea", title="X", metadata=["tags"])
        self.assertEqual(failed.exception.code, "invalid_input")
        self.assertFalse((self.root / PATH).exists())

    def test_create_metadata_rejects_invalid_candidate(self):
        with self.assertRaises(WriteFailure) as failed:
            self.writer.create_note(PATH, kind="idea", title="X", metadata={"status": "completed"})
        self.assertEqual(failed.exception.code, "invalid_candidate")
        self.assertFalse((self.root / PATH).exists())

        research_path = "04_research/R.md"
        (self.root / "04_research").mkdir(exist_ok=True)
        with self.assertRaises(WriteFailure) as failed:
            self.writer.create_note(research_path, kind="research", title="R", metadata={"priority": "high"})
        self.assertEqual(failed.exception.code, "invalid_candidate")
        self.assertFalse((self.root / research_path).exists())

    def test_create_metadata_dry_run_writes_nothing(self):
        result = self.writer.create_note(PATH, kind="idea", title="DryMeta", metadata={"tags": ["d"]}, dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertFalse((self.root / PATH).exists())

    def test_create_without_metadata_is_unchanged(self):
        path1 = "01_ideas/Unchanged1.md"
        path2 = "01_ideas/Unchanged2.md"
        self.writer.create_note(path1, kind="idea", title="Same")
        self.writer.create_note(path2, kind="idea", title="Same", metadata=None)
        self.assertEqual((self.root / path1).read_bytes(), (self.root / path2).read_bytes())

    def test_create_metadata_reads_mapping_once(self):
        self.writer.create_note(PATH, kind="idea", title="Shift", metadata=_ShiftingMapping())
        snap = self.repo.read_snapshot(PATH)
        self.assertEqual(snap.metadata.tags, ["a"])
        self.assertNotEqual(snap.metadata.id, "forged-id")

    def test_create_metadata_rejects_str_subclass_key(self):
        with self.assertRaises(WriteFailure) as failed:
            self.writer.create_note(PATH, kind="idea", title="X", metadata={_AliasKey("id"): "forged"})
        self.assertEqual(failed.exception.code, "immutable_field")
        self.assertFalse((self.root / PATH).exists())

    def test_create_metadata_rejects_before_catalog_and_id(self):
        def failing(*_args, **_kwargs):
            raise AssertionError("new_uuid must not be called")

        cases = (
            ({"id": "x"}, "immutable_field"),
            ({"status": "archived"}, "archive_out_of_scope"),
            ({"tags": 1}, "invalid_input"),
        )
        for meta, code in cases:
            with self.subTest(meta=meta):
                writer = NoteWriter(
                    self.repo, WritePolicy(enabled=True, external_writers_stopped=True), new_uuid=failing,
                )
                blocked = mock.patch(
                    "knowledge_service.write_service._catalog", side_effect=AssertionError("catalog must not be called"),
                )
                with blocked, self.assertRaises(WriteFailure) as failed:
                    writer.create_note(PATH, kind="idea", title="X", register=True, metadata=meta)
                self.assertEqual(failed.exception.code, code)
                self.assertFalse((self.root / PATH).exists())

    def test_create_metadata_accepts_null_value(self):
        (self.root / "02_projects").mkdir(exist_ok=True)
        self.writer.create_note(
            "02_projects/P.md", kind="project", title="P", metadata={"target_date": None, "tags": ["p"]},
        )
        snap = self.repo.read_snapshot("02_projects/P.md")
        self.assertEqual(snap.metadata.tags, ["p"])
        self.assertEqual(snap.state, NoteState.DRAFT)

    def test_patch_reads_mapping_once(self):
        created = self.writer.create_note(PATH, kind="idea", title="Initial")
        self.writer.patch_note(PATH, created.revision, _ShiftingMapping())
        snap = self.repo.read_snapshot(PATH)
        self.assertEqual(snap.metadata.tags, ["a"])
        self.assertNotEqual(snap.metadata.id, "forged-id")

    def test_patch_rejects_str_subclass_key(self):
        created = self.writer.create_note(PATH, kind="idea", title="Initial")
        before = (self.root / PATH).read_bytes()
        with self.assertRaises(WriteFailure) as failed:
            self.writer.patch_note(PATH, created.revision, {_AliasKey("id"): "forged"})
        self.assertEqual(failed.exception.code, "immutable_field")
        self.assertEqual((self.root / PATH).read_bytes(), before)

    def test_patch_rejects_non_mapping(self):
        created = self.writer.create_note(PATH, kind="idea", title="Initial")
        before = (self.root / PATH).read_bytes()
        with self.assertRaises(WriteFailure) as failed:
            self.writer.patch_note(PATH, created.revision, ["title"])
        self.assertEqual(failed.exception.code, "invalid_input")
        self.assertEqual((self.root / PATH).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
