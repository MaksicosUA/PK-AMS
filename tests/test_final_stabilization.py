from dataclasses import FrozenInstanceError, replace
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from knowledge_service.archive import ArchiveService, RecoveryEngine
from knowledge_service.audit import AuditVault, NoteCatalog
from knowledge_service.config import VaultConfig
from knowledge_service.journal import RecoveryJournal
from knowledge_service.knowledge_graph import KnowledgeGraph
from knowledge_service.query_types import NoteSelector
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.search import SearchFilters, SearchIndex
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import CommitUnknown, WriteFailure, WritePolicy

from tests.fixtures import note, put


SOURCE = "01_ideas/Current.md"
PROJECT = "02_projects/Main.md"
ID = "current-id"
POLICY = WritePolicy(True, True)


class FinalStabilizationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.outer = self.base / "Obsidian"
        self.root = self.outer / "Libraries" / "Team" / "KnowLedgeVault"
        self.root.mkdir(parents=True)

    def repository(self, obsidian_root=None):
        return MarkdownRepository(VaultConfig(self.root, obsidian_root or self.root.parent))

    @staticmethod
    def audit(repository):
        return AuditVault(repository, repository.config.obsidian_prefix).run()

    def hashes(self):
        return {path: sha256(path.read_bytes()).hexdigest() for path in self.base.rglob("*") if path.is_file()}

    def cli(self, obsidian_root, *arguments, code=0):
        process = subprocess.run(
            [sys.executable, "-m", "knowledge_service", "--vault-root", str(self.root),
             "--obsidian-root", str(obsidian_root), "--json", *arguments],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(process.returncode, code, (process.stdout, process.stderr))
        return json.loads(process.stdout or process.stderr)

    def test_r01_clean_same_parent_and_nested_roots_allow_id_reads(self):
        put(self.root, SOURCE, note(note_id=ID, body="Notebook passage."))
        before = self.hashes()
        for obsidian_root in (self.root, self.root.parent, self.outer):
            with self.subTest(obsidian_root=obsidian_root):
                report = self.audit(self.repository(obsidian_root))
                self.assertEqual(report.recovery.state, "clean")
                self.assertEqual(report.error_count, 0)
                self.assertTrue(report.catalog.id_inventory_complete)
                self.assertEqual(report.catalog.by_id(ID).path, SOURCE)
        self.assertEqual(self.cli(self.outer, "get", "--id", ID)["body"], "Notebook passage.")
        self.assertEqual(self.cli(self.outer, "search", "notebook")["total"], 1)
        self.assertEqual(self.cli(self.outer, "audit")["recovery"]["state"], "clean")
        self.assertEqual(self.hashes(), before)
        self.assertFalse(list(self.outer.rglob(".pkams-recovery-*")))

    def test_r01_nested_reader_finds_same_pending_intent_and_fails_closed(self):
        source = put(self.root, SOURCE, note(note_id=ID))
        (self.root / "09_archive").mkdir()
        writer_repo = self.repository()
        reader_repo = self.repository(self.outer)
        prepare = RecoveryJournal.prepare

        def pause_after_prepare(journal, intent):
            prepare(journal, intent)
            raise OSError("fixture interrupted after durable intent")

        with patch.object(RecoveryJournal, "prepare", pause_after_prepare), self.assertRaises(CommitUnknown):
            ArchiveService(writer_repo, POLICY, today=lambda: date(2026, 1, 3)).archive_note(
                SOURCE, sha256(source.read_bytes()).hexdigest()
            )

        before = self.hashes()
        for obsidian_root in (self.root, self.root.parent, self.outer):
            report = self.audit(self.repository(obsidian_root))
            self.assertEqual(report.recovery.state, "cancel_pending")
            self.assertFalse(report.catalog.id_inventory_complete)
            with self.assertRaises(ReadFailure) as failure:
                report.catalog.by_id(ID)
            self.assertEqual(failure.exception.code, "id_inventory_unknown")
            self.assertEqual(report.catalog.by_path(SOURCE).metadata.id, ID)
        self.assertEqual(self.cli(self.outer, "recovery-status", code=1)["state"], "cancel_pending")
        self.assertEqual(self.cli(self.outer, "get", "--id", ID, code=2)["error"], "id_inventory_unknown")
        with self.assertRaises(WriteFailure) as failure:
            RecoveryEngine(reader_repo, POLICY).recover()
        self.assertEqual(failure.exception.code, "recovery_scope")
        with self.assertRaises(WriteFailure) as failure:
            NoteWriter(reader_repo, POLICY).create_note("01_ideas/Blocked.md", kind="idea", title="Blocked")
        self.assertEqual(failure.exception.code, "recovery_scope")
        self.assertEqual(self.hashes(), before)

        self.assertEqual(RecoveryEngine(writer_repo, POLICY).recover().state, "cancelled")
        self.assertEqual(self.audit(reader_repo).catalog.by_id(ID).path, SOURCE)
        self.assertEqual(source.read_bytes(), note(note_id=ID))

    def test_r01_nested_reader_rejects_corrupt_journal_without_writing(self):
        put(self.root, SOURCE, note(note_id=ID))
        key = sha256(bytes(self.root)).hexdigest()
        journal = self.root.parent.parent / f".pkams-recovery-{key}"
        journal.mkdir(mode=0o700)
        pending = put(journal, "pending.json", b"fixture incomplete record")
        pending.chmod(0o600)
        before = self.hashes()
        for mode, expected in ((0o700, "recovery_journal_invalid"), (0o755, "recovery_journal_unsafe")):
            with self.subTest(mode=mode):
                journal.chmod(mode)
                report = self.cli(self.outer, "audit", code=1)
                self.assertEqual(report["recovery"], {"state": "manual_review", "issue_code": expected})
                self.assertEqual(self.cli(self.outer, "get", "--id", ID, code=2)["error"], "id_inventory_unknown")
                self.assertEqual(self.cli(self.outer, "get", "--path", SOURCE)["id"], ID)
                self.assertEqual(self.hashes(), before)

    def test_r02_invalid_metadata_source_has_no_membership_and_keeps_body_links(self):
        project_link = b'projects: ["[[KnowLedgeVault/02_projects/Main]]"]'
        misplaced = "09_archive/Misplaced.md"
        archived = "09_archive/Archived.md"
        put(self.root, PROJECT, note(kind="project", status="active", note_id="project-id"))
        put(self.root, misplaced, note(kind="task", status="todo", note_id=ID, body="[[Main]]\n").replace(
            b"projects: []", project_link))
        put(self.root, archived, note(kind="task", status="archived", note_id="archived-id",
            extra='archived_on: "2026-01-02"\narchived_from_status: todo\n').replace(b"projects: []", project_link))
        report = self.audit(self.repository())
        graph = KnowledgeGraph(report)
        selector = NoteSelector(id="project-id")
        context = graph.get_project_context(selector, include_archived=True)
        roles = {doc.node.path: doc.role for doc in context.documents}
        self.assertEqual(roles, {PROJECT: "project", misplaced: "linked", archived: "member"})
        self.assertEqual([doc.node.path for doc in graph.get_project_context(selector).documents], [PROJECT])
        self.assertEqual(context.edges.rejected_total, 1)
        rejected = next(edge for edge in context.edges.items if edge.validity.value == "rejected")
        self.assertEqual((rejected.source, rejected.target, rejected.validation_code),
                         (misplaced, PROJECT, "invalid_note_source"))
        self.assertEqual({(edge.source, edge.role.value) for edge in report.backlinks(PROJECT)},
                         {(misplaced, "body"), (archived, "projects")})
        search = SearchIndex(report)
        matches = search.search(filters=SearchFilters(projects=("project-id",), include_archived=True))
        self.assertEqual([hit.path for hit in matches.results], [archived])
        self.assertIn("invalid_note_source", {issue.code for issue in report.diagnostics})

    def test_r03_catalog_owns_maps_and_isolates_nested_metadata_on_input_and_output(self):
        repo = self.repository()
        raw = note(note_id=ID, extra="custom: {sections: [{items: [original]}]}\n")
        snapshot = repo.decode_snapshot(SOURCE, raw)
        notes = {SOURCE: snapshot}
        catalogue = NoteCatalog(notes)
        notes[SOURCE] = repo.decode_snapshot(SOURCE, note(note_id="after-id"))
        snapshot.metadata.tags.append("external")
        snapshot.metadata.model_extra["custom"]["sections"][0]["items"].append("external")
        snapshot.metadata.model_fields_set.add("external")
        via_mapping = catalogue.notes[SOURCE]
        via_mapping.metadata.projects.append("[[Unrelated]]")
        via_mapping.metadata.model_extra["custom"]["sections"][0]["items"].clear()
        via_lookup = catalogue.by_path(SOURCE)
        via_lookup.metadata.tags.append("output")
        via_lookup.metadata.model_fields_set.clear()

        current = catalogue.by_id(ID)
        self.assertEqual(current.metadata.id, ID)
        self.assertEqual(current.metadata.projects, [])
        self.assertEqual(current.metadata.tags, [])
        self.assertEqual(current.metadata.model_extra, {"custom": {"sections": [{"items": ["original"]}]}})
        self.assertIn("custom", current.metadata.model_fields_set)
        self.assertEqual(catalogue.ids[ID], (SOURCE,))
        with self.assertRaises(TypeError):
            catalogue.notes[SOURCE] = notes[SOURCE]
        with self.assertRaises(TypeError):
            catalogue.ids[ID] = ("01_ideas/Else.md",)
        with self.assertRaises(FrozenInstanceError):
            catalogue.id_inventory_complete = False
        with self.assertRaises(ReadFailure) as failure:
            catalogue.by_id("after-id")
        self.assertEqual(failure.exception.code, "not_found")

    def test_r03_mismatched_path_hint_and_metadata_id_are_rejected(self):
        snapshot = self.repository().decode_snapshot(SOURCE, note(note_id=ID))
        for key, candidate in (
            ("01_ideas/Wrong.md", snapshot),
            (SOURCE, replace(snapshot, id_hint="wrong-id")),
            (SOURCE, replace(snapshot, metadata=snapshot.metadata.model_copy(update={"id": "wrong-id"}))),
            (SOURCE, replace(snapshot, metadata=None)),
        ):
            with self.subTest(key=key, hint=candidate.id_hint), self.assertRaises(ReadFailure) as failure:
                NoteCatalog({key: candidate})
            self.assertEqual(failure.exception.code, "catalog_identity_mismatch")

    def test_r03_old_and_new_projections_keep_their_own_id_and_membership(self):
        raw_project = note(kind="project", status="active", note_id="first-id")
        project = put(self.root, PROJECT, raw_project)
        related = note(note_id=ID).replace(b"projects: []", b'projects: ["[[KnowLedgeVault/02_projects/Main]]"]')
        fixture = put(self.root, SOURCE, related)
        repo = self.repository()
        before = self.audit(repo)
        old_search, old_graph = SearchIndex(before), KnowledgeGraph(before)
        before.catalog.by_id(ID).metadata.projects.clear()

        project.write_bytes(raw_project.replace(b"first-id", b"second-id"))
        fixture.write_bytes(note(note_id=ID))
        after = self.audit(repo)
        new_search, new_graph = SearchIndex(after), KnowledgeGraph(after)
        self.assertEqual(before.catalog.by_id("first-id").metadata.id, "first-id")
        self.assertEqual(after.catalog.by_id("second-id").metadata.id, "second-id")
        self.assertEqual(old_search.search(filters=SearchFilters(projects=("first-id",))).total, 1)
        self.assertEqual(new_search.search(filters=SearchFilters(projects=("second-id",))).total, 0)
        self.assertEqual([doc.role for doc in old_graph.get_project_context(NoteSelector(id="first-id")).documents],
                         ["project", "member"])
        self.assertEqual([doc.role for doc in new_graph.get_project_context(NoteSelector(id="second-id")).documents],
                         ["project"])


if __name__ == "__main__":
    unittest.main()
