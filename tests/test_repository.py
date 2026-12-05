from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from knowledge_service.config import VaultConfig
from knowledge_service.domain import NoteState
from knowledge_service.repository import MarkdownRepository, ReadFailure

from tests.fixtures import note, put


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.obsidian = Path(temporary.name)
        self.root = self.obsidian / "KnowLedgeVault"
        self.root.mkdir()
        self.repo = MarkdownRepository(VaultConfig(self.root, self.obsidian))

    def test_reads_unicode_and_preserves_exact_revision(self):
        raw = note(body="# Простір & Україна\n")
        path = "01_ideas/Щоденний запис & ідея.md"
        put(self.root, path, raw)
        snapshot = self.repo.read_snapshot(path)
        self.assertEqual(snapshot.revision, sha256(raw).hexdigest())
        self.assertEqual(snapshot.body, "# Простір & Україна\n")
        self.assertEqual(snapshot.state, NoteState.DRAFT)

    def test_inventory_excludes_non_note_content_but_allows_safe_link_targets(self):
        paths = (
            "README.md", "AGENTS.md", "CLAUDE.md", "templates/idea.md", "attachments/photo.png",
            "01_ideas/Real.md", "Root note.md", ".obsidian/ignored.md", ".git/ignored.md",
            "01_ideas/.hidden.md", "01_ideas/blob.dat",
        )
        for path in paths:
            put(self.root, path, b"fixture")
        view = self.repo.inventory()
        self.assertEqual(set(view.note_paths), {"01_ideas/Real.md", "Root note.md"})
        self.assertIn("attachments/photo.png", view.entries)
        self.assertIn("README.md", view.entries)
        self.assertNotIn(".obsidian/ignored.md", view.entries)
        with self.assertRaises(ReadFailure):
            self.repo.read_snapshot("templates/idea.md")

    def test_blocks_path_traversal_symlinks_hard_links_and_special_files(self):
        external = put(self.obsidian, "Outside.md", b"outside fixture")
        note_dir = self.root / "01_ideas"
        note_dir.mkdir()
        (note_dir / "link.md").symlink_to(external)
        (self.root / "linked-dir").symlink_to(self.obsidian, target_is_directory=True)
        os.link(external, note_dir / "hard.md")
        os.mkfifo(note_dir / "fifo.md")

        for path in ("../Outside.md", str(external), "01_ideas//link.md", "01_ideas/./link.md",
                     "01_ideas\\link.md", "C:/Outside.md", ".git/ignored.md", "01_ideas/link.md",
                     "linked-dir/Outside.md", "01_ideas/hard.md", "01_ideas/fifo.md"):
            with self.subTest(path=path), self.assertRaises(ReadFailure):
                self.repo.read_snapshot(path)
        self.assertEqual(external.read_bytes(), b"outside fixture")
        self.assertEqual(self.repo.inventory().note_paths, ())
        codes = {item.code for item in self.repo.inventory().diagnostics}
        self.assertTrue({"symbolic_link", "hard_link", "special_file"} <= codes)

    def test_rejects_symlinked_root_and_reports_permission_boundary(self):
        alias = self.obsidian / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        other = MarkdownRepository(VaultConfig(alias, self.obsidian))
        with self.assertRaises(ReadFailure):
            other.inventory()
        with self.assertRaises(ValueError):
            VaultConfig(self.obsidian, self.root)

    def test_enforces_document_size_and_archive_placement(self):
        put(self.root, "01_ideas/Big.md", b"x" * 257)
        limited = MarkdownRepository(VaultConfig(self.root, self.obsidian, max_document_bytes=256))
        with self.assertRaises(ReadFailure) as failure:
            limited.read_snapshot("01_ideas/Big.md")
        self.assertEqual(failure.exception.code, "document_size")

        put(self.root, "09_archive/Active.md", note(note_id="old-id"))
        snapshot = self.repo.read_snapshot("09_archive/Active.md")
        self.assertEqual(snapshot.state, NoteState.INVALID)
        self.assertEqual(snapshot.id_hint, "old-id")
        self.assertIn("archive_location", {d.code for d in snapshot.diagnostics})


if __name__ == "__main__":
    unittest.main()
