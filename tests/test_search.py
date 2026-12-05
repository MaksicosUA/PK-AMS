from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from knowledge_service.audit import AuditVault
from knowledge_service.config import VaultConfig
from knowledge_service.query_types import Page
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.search import SearchFilters, SearchIndex

from tests.fixtures import note, put


class SearchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.obsidian = Path(temporary.name)
        self.root = self.obsidian / "KnowLedgeVault"
        self.root.mkdir()

    def index(self):
        repository = MarkdownRepository(VaultConfig(self.root, self.obsidian))
        return SearchIndex(AuditVault(repository, repository.config.obsidian_prefix).run())

    def test_matches_ukrainian_english_and_russian_and_preserves_original_snippets(self):
        path = "05_knowledge/Multilingual.md"
        body = "Початок. КИІ\u0308В і ПАМ’ЯТЬ. STORAGE. Поиск и ЁЛКА."
        put(self.root, path, note(kind="knowledge", status="verified", note_id="sample", body=body))
        index = self.index()
        result = index.search("київ пам'ять storage поиск ёлка").results[0]
        self.assertEqual((result.id, result.path, result.snippet_field), ("sample", path, "body"))
        self.assertIn("ПАМ’ЯТЬ", result.snippet)
        self.assertEqual(index.search("елка").total, 0)
        self.assertEqual(index.search("stor").total, 0)

    def test_ranks_title_tag_and_body_deterministically_and_paginates(self):
        put(self.root, "01_ideas/Title.md", note(title="Alpha", note_id="one"))
        put(self.root, "01_ideas/Tag.md", note(title="Other").replace(b"tags: []", b"tags: [alpha]"))
        put(self.root, "01_ideas/B.md", note(title="Other", body="alpha"))
        put(self.root, "01_ideas/A.md", note(title="Other", body="alpha"))
        index = self.index()
        first = index.search("alpha", page=Page(2, 0))
        second = index.search("alpha", page=Page(2, first.next_offset))
        self.assertEqual([Path(r.path).stem for r in first.results + second.results], ["Title", "Tag", "A", "B"])
        self.assertGreater(first.results[0].score, first.results[1].score)
        self.assertEqual((first.total, second.next_offset), (4, None))
        self.assertEqual(index.search("ALPHA", page=Page(2, 0)), first)

    def test_filters_are_conjunctive_and_use_resolved_projects(self):
        target = "02_projects/Project.md"
        put(self.root, target, note(kind="project", status="active", note_id="project-id"))
        passing = note(kind="task", status="doing", body="term")
        # The domain status is in_progress. Keep a second note with valid but different status.
        passing = passing.replace(b"status: doing", b"status: in_progress").replace(
            b"projects: []", b'projects: ["[[KnowLedgeVault/02_projects/Project]]"]',
        ).replace(b"tags: []", "tags: [ТЕГ, work/sub]".encode())
        put(self.root, "03_tasks/Pass.md", passing)
        put(self.root, "03_tasks/Other.md", passing.replace(b"in_progress", b"todo"))
        put(self.root, "03_tasks/Wrong date.md", passing.replace(b"2026-01-01", b"2025-01-01"))
        put(self.root, "03_tasks/No project.md", passing.replace(
            b'projects: ["[[KnowLedgeVault/02_projects/Project]]"]', b"projects: []",
        ))
        result = self.index().search(
            "term", filters=SearchFilters(note_type="task", status="in_progress", tags=("#тег", "WORK/SUB"),
                                          projects=("project-id",), created_from=date(2026, 1, 1),
                                          created_to=date(2026, 1, 1), updated_from=date(2026, 1, 2),
                                          updated_to=date(2026, 1, 2)),
        )
        self.assertEqual([row.path for row in result.results], ["03_tasks/Pass.md"])

    def test_archive_legacy_and_excluded_files(self):
        put(self.root, "00_inbox/Legacy.md", b"# legacy\nbody needle")
        put(self.root, "09_archive/Archived legacy.md", b"needle")
        put(self.root, "09_archive/Archived.md", note(
            note_id="saved", status="archived", extra='archived_on: "2026-01-02"\narchived_from_status: new\n', body="needle"))
        for path in ("templates/example.md", "attachments/file.md", "README.md"):
            put(self.root, path, b"needle")
        index = self.index()
        current = index.search("needle")
        self.assertEqual(current.total, 1)
        self.assertIsNone(current.results[0].id)
        self.assertIsNone(current.results[0].type)
        self.assertEqual(index.search("00_inbox/Legacy.md").results[0].path, "00_inbox/Legacy.md")
        self.assertEqual(index.search("needle", filters=SearchFilters(include_archived=True)).total, 3)
        self.assertEqual(index.search("needle", filters=SearchFilters(note_type="inbox")).total, 0)

    def test_limits_and_validation(self):
        put(self.root, "01_ideas/Long.md", note(body="x " * 1000 + "needle" + " z" * 1000))
        index = self.index()
        self.assertLessEqual(len(index.search("needle").results[0].snippet), 180)
        self.assertEqual(index.search(None, page=Page(2, 100)).results, ())
        for action in (lambda: Page(101), lambda: index.search("***"),
                       lambda: SearchFilters(created_from=date(2026, 2, 1), created_to=date(2026, 1, 1)),
                       lambda: index.search("needle", filters=SearchFilters(projects=("missing",)))):
            with self.subTest(action=action), self.assertRaises(ReadFailure):
                action()
