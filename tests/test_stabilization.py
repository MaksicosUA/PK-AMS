from datetime import date
from hashlib import sha256
import json
import multiprocessing
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from knowledge_service.audit import AuditVault
from knowledge_service.config import VaultConfig
from knowledge_service.domain import NoteState
from knowledge_service.knowledge_graph import KnowledgeGraph
from knowledge_service.links import _allocate_slug, parse_body
from knowledge_service.query_types import NoteSelector
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.search import SearchFilters, SearchIndex
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import WriteFailure, WritePolicy
from knowledge_service.yaml_codec import YamlCodec

from tests.fixtures import note, put
from tests.test_archive import initialise
from tests.test_recovery import crash_worker


class StabilizationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "Obsidian" / "KnowLedgeVault"
        self.root.mkdir(parents=True)
        self.repository = MarkdownRepository(VaultConfig(self.root, self.root.parent))
        self.writer = NoteWriter(self.repository, WritePolicy(True, True), today=lambda: date(2026, 1, 3))

    def cli(self, *args, code=0, root=None):
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_service", "--vault-root", str(root or self.root), "--json", *args],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result

    def audit(self):
        return AuditVault(self.repository, self.repository.config.obsidian_prefix).run()

    def test_f01_unknown_id_owners_block_id_selectors_but_keep_path_reads(self):
        project = "02_projects/Project.md"
        put(self.root, project, note(kind="project", status="active", note_id="project-id"))
        invalid = put(self.root, "01_ideas/Incomplete.md", b"---\nunfinished header\n")
        audit = self.audit()
        for action in (
            lambda: audit.catalog.by_id("project-id"),
            lambda: KnowledgeGraph(audit).get_project_context(NoteSelector(id="project-id")),
            lambda: SearchIndex(audit).search(filters=SearchFilters(projects=("project-id",))),
        ):
            with self.assertRaises(ReadFailure) as error:
                action()
            self.assertEqual(error.exception.code, "id_inventory_unknown")
        for command in (("get", "--id", "project-id"), ("backlinks", "--id", "project-id"),
                        ("graph", "--id", "project-id"), ("search", "--project", "project-id")):
            error = json.loads(self.cli(*command, code=2).stderr)
            self.assertEqual(error["error"], "id_inventory_unknown")
        by_path = json.loads(self.cli("get", "--path", project).stdout)
        self.assertEqual(by_path["id"], "project-id")

        invalid.write_bytes(note(status="wrong", note_id="another-id"))
        audit = self.audit()
        self.assertGreater(audit.error_count, 0)
        self.assertEqual(audit.catalog.by_id("project-id").path, project)

    def test_f01_read_failure_and_inventory_drift_fail_closed(self):
        project = "02_projects/Project.md"
        other = "01_ideas/Other.md"
        put(self.root, project, note(kind="project", status="active", note_id="project-id"))
        put(self.root, other, note())
        original_read = self.repository.read_snapshot

        def unreadable(path, *, expected=None):
            if path == other:
                raise ReadFailure("file_read", "Fixture read unavailable")
            return original_read(path, expected=expected)

        def unstable(path, *, expected=None):
            snapshot = original_read(path, expected=expected)
            if path == other:
                put(self.root, "01_ideas/Added.md", note())
            return snapshot

        for read in (unreadable, unstable):
            with self.subTest(read=read.__name__), patch.object(self.repository, "read_snapshot", side_effect=read):
                audit = self.audit()
                with self.assertRaises(ReadFailure) as error:
                    audit.catalog.by_id("project-id")
                self.assertEqual(error.exception.code, "id_inventory_unknown")
                self.assertEqual(audit.catalog.by_path(project).path, project)

    def test_f01_duplicate_id_blocks_writes_without_changing_bytes(self):
        source = "01_ideas/First.md"
        duplicate = "01_ideas/Other.md"
        raw = note(note_id="same-id")
        first = put(self.root, source, raw)
        second = put(self.root, duplicate, raw)
        revision = sha256(raw).hexdigest()
        for action in (
            lambda: self.writer.patch_note(source, revision, {"title": "Edit"}),
            lambda: self.writer.replace_body(source, revision, "New body"),
            lambda: self.writer.register_note(source, revision),
        ):
            with self.assertRaises(WriteFailure) as error:
                action()
            self.assertEqual(error.exception.code, "duplicate_id")
        self.assertEqual(first.read_bytes(), raw)
        self.assertEqual(second.read_bytes(), raw)
        second.write_bytes(b"---\nunfinished header\n")
        with self.assertRaises(WriteFailure) as error:
            self.writer.patch_note(source, revision, {"title": "Edit"})
        self.assertEqual(error.exception.code, "id_inventory_unknown")
        self.assertEqual(first.read_bytes(), raw)

    def test_f02_slug_allocation_preserves_explicit_suffixes_with_linear_probes(self):
        class CountedSet(set):
            probes = 0

            def __contains__(self, candidate):
                self.probes += 1
                return super().__contains__(candidate)

        headings = ["daily", "daily-1", "daily", "daily-2", "daily"]
        count = 1200
        names = CountedSet()
        suffixes = {}
        for slug in headings + ["daily"] * count:
            _allocate_slug(slug, names, suffixes)
        self.assertLess(names.probes, 3 * len(names))
        first_five = {"daily", "daily-1", "daily-2", "daily-2-1", "daily-3"}
        self.assertEqual(names, first_five | {f"daily-{index}" for index in range(4, count + 4)})
        markdown = "".join(f"# {slug}\n\n" for slug in headings)
        snapshot = YamlCodec().decode("headings.md", markdown.encode())
        self.assertEqual(parse_body(snapshot).slugs, first_five)

    def test_f03_pending_recovery_reports_nonzero_cli_status_and_keeps_bytes(self):
        context = multiprocessing.get_context("fork")
        cases = (
            ("intent_durable", "cancel_pending"),
            ("target_published", "complete_move"),
            ("source_unlinked", "finalize_move"),
            ("intent_durable", "manual_review"),
        )
        for index, (point, state) in enumerate(cases):
            with self.subTest(state=state):
                base = self.base / f"case-{index}"
                root, raw = initialise(base)
                receive, send = context.Pipe(duplex=False)
                worker = context.Process(target=crash_worker, args=(root, sha256(raw).hexdigest(), point, send, "archive"))
                worker.start()
                send.close()
                try:
                    self.assertTrue(receive.poll(6))
                    self.assertEqual(receive.recv(), point)
                finally:
                    if worker.is_alive():
                        worker.kill()
                    worker.join(5)
                    receive.close()
                self.assertEqual(worker.exitcode, -9)
                worker.close()
                if state == "manual_review":
                    journal = next(base.glob(".pkams-recovery-*/pending.json"))
                    journal.write_bytes(b"incomplete journal record")

                def hashes():
                    return {p: sha256(p.read_bytes()).hexdigest() for p in base.rglob("*") if p.is_file()}

                expected_code = "recovery_journal_invalid" if state == "manual_review" else "recovery_pending"
                before = hashes()
                result = json.loads(self.cli("audit", code=1, root=root).stdout)
                self.assertEqual(result["recovery"], {"state": state, "issue_code": expected_code})
                self.assertIn(expected_code, {item["code"] for item in result["diagnostics"]})
                self.assertEqual(json.loads(self.cli("recovery-status", code=1, root=root).stdout)["state"], state)
                self.assertEqual(json.loads(self.cli("recover", "--dry-run", code=1, root=root).stdout)["state"], state)
                search = json.loads(self.cli("search", code=1, root=root).stdout)
                self.assertIn(expected_code, {item["code"] for item in search["diagnostics"]["items"]})
                self.assertEqual(hashes(), before)

    def test_f03_recovery_check_unavailable_is_reported_without_private_detail(self):
        with patch("knowledge_service.archive.RecoveryEngine.status", side_effect=ReadFailure("failure", "private detail")):
            report = self.audit()
        self.assertEqual(report.recovery.state, "unavailable")
        self.assertEqual(report.error_count, 1)
        self.assertEqual(report.diagnostics[0].code, "recovery_check_unavailable")
        self.assertNotIn("private detail", report.diagnostics[0].message)

    def test_f04_create_protects_short_links_and_keeps_qualified_links(self):
        put(self.root, "01_ideas/Shared.md", note())
        destination = "05_knowledge/Shared.md"
        (self.root / "05_knowledge").mkdir()
        ref = put(self.root, "README.md", b"[[Shared]]")
        for preview in (True, False):
            with self.assertRaises(WriteFailure) as error:
                self.writer.create_note(destination, kind="knowledge", title="Shared", dry_run=preview)
            self.assertEqual(error.exception.code, "create_link_conflict")
            self.assertFalse((self.root / destination).exists())
            self.assertEqual(ref.read_bytes(), b"[[Shared]]")

        qualified = b"[[KnowLedgeVault/01_ideas/Shared]]"
        ref.write_bytes(qualified)
        put(self.root, "02_projects/Reference.md", qualified)
        self.assertTrue(self.writer.create_note(destination, kind="knowledge", title="Shared").changed)
        self.assertEqual(ref.read_bytes(), qualified)
        self.assertEqual(len(self.audit().backlinks("01_ideas/Shared.md")), 1)

    def test_f05_invalid_typed_links_are_evidence_and_do_not_supply_neighbors(self):
        idea = "01_ideas/Idea.md"
        task = "03_tasks/Task.md"
        decision = "06_decisions/Decision.md"
        legacy = "02_projects/Legacy.md"
        put(self.root, idea, note(title="Idea"))
        raw = note(kind="task", status="todo")
        valid_project = b'"[[KnowLedgeVault/02_projects/Legacy]]"'
        invalid_project = b'"[[KnowLedgeVault/01_ideas/Idea]]"'
        task_file = put(self.root, task, raw.replace(b"projects: []", b"projects: [" + invalid_project + b"]"))
        put(self.root, decision, note(kind="decision", status="proposed", extra='supersedes: ["[[Idea]]"]\n'))
        put(self.root, legacy, b"# Older project")

        audit = self.audit()
        graph = KnowledgeGraph(audit)
        related = graph.get_related_notes(NoteSelector(path=task))
        self.assertEqual([node.path for node in related.nodes], [task])
        self.assertEqual(related.edges.items[0].validity.value, "rejected")
        self.assertEqual(related.edges.items[0].validation_code, "wrong_target_type")
        self.assertEqual(related.edges.items[0].target, idea)
        self.assertEqual((related.edges.unresolved_total, related.edges.rejected_total), (1, 1))
        self.assertEqual(graph.find_orphan_notes().total, 4)
        self.assertEqual(audit.backlinks(idea), ())

        task_file.write_bytes(raw.replace(b"projects: []", b"projects: [" + valid_project + b"]") + b"\n[[Idea]]")
        audit = self.audit()
        graph = KnowledgeGraph(audit)
        self.assertEqual([edge.role.value for edge in audit.backlinks(idea)], ["body"])
        context = graph.get_project_context(NoteSelector(path=legacy))
        self.assertEqual([item.role for item in context.documents], ["project", "member"])
        self.assertEqual(context.edges.legacy_unverified_total, 1)
        results = SearchIndex(audit).search(filters=SearchFilters(projects=(legacy,)))
        self.assertEqual([hit.path for hit in results.results], [task])
        self.assertEqual(graph.find_orphan_notes().total, 1)

    def test_f06_manifest_requires_markdown_parser_with_upstream_security_fixes(self):
        source = Path(__file__).resolve().parents[1]
        manifest = tomllib.loads((source / "pyproject.toml").read_text())
        requirements = [item for item in manifest["project"]["dependencies"] if item.startswith("markdown-it-py")]
        self.assertEqual(requirements, ["markdown-it-py>=4.3.0,<5"])

    def test_f07_yaml_validation_never_serializes_user_values_in_diagnostics(self):
        marker = "ordinary-nonstandard-kind"
        raw = note(kind=marker).replace(b"id: \"\"", b"id: sample-id")
        path = "01_ideas/Custom.md"
        put(self.root, path, raw)
        for command in (("audit",), ("graph",), ("search",)):
            result = self.cli(*command, code=1)
            self.assertNotIn(marker, result.stdout + result.stderr)
            parsed = json.loads(result.stdout)
            diagnostics = parsed["diagnostics"]
            if isinstance(diagnostics, dict):
                diagnostics = diagnostics["items"]
            item = next(d for d in diagnostics if d["code"] == "invalid_metadata")
            self.assertEqual((item["field"], item["line"]), ("type", 4))
        revision = json.loads(self.cli("get", "--path", path, code=1).stdout)["revision"]
        self.assertNotIn(marker, self.cli("patch", "--path", path, "--expected-revision", revision,
                                          "--changes", '{"title":"Edit"}', "--dry-run", code=2).stderr)
        with self.assertRaises(WriteFailure) as failure:
            self.writer.create_note("01_ideas/Preview.md", kind="idea", title="", dry_run=True)
        self.assertEqual(failure.exception.code, "invalid_candidate")

    def test_f08_tag_filter_and_yaml_reject_numeric_tags_and_allow_names(self):
        codec = YamlCodec()
        for value in ("1984", "١٩٨٤", "Ⅳ"):
            with self.subTest(tag=value):
                raw = note().replace(b"tags: []", f'tags: ["{value}"]'.encode())
                self.assertIs(codec.decode("note.md", raw).state, NoteState.INVALID)
                with self.assertRaises(ReadFailure) as error:
                    SearchFilters(tags=(value,))
                self.assertEqual(error.exception.code, "invalid_filter")
        raw = note().replace(b"tags: []", 'tags: ["y1984", "Робота/план", "🤖"]'.encode())
        put(self.root, "01_ideas/Note.md", raw)
        report = self.audit()
        self.assertEqual(report.error_count, 0)
        result = SearchIndex(report).search(filters=SearchFilters(tags=("Y1984", "#робота/ПЛАН", "🤖")))
        self.assertEqual(result.total, 1)

    def test_f09_snippets_include_matches_late_in_title_tag_or_legacy_path(self):
        title_start = "Початок " * 27
        put(self.root, "01_ideas/Title.md", note(title=title_start + "КИІ\u0308В", body="Other words"))
        tag_markup = f'tags: ["{"z" * 190}-Needle"]'.encode()
        put(self.root, "01_ideas/Tag.md", note().replace(b"tags: []", tag_markup))
        put(self.root, f'00_inbox/{"a" * 190}-Pathmatch/Legacy.md', b"Other words")
        index = SearchIndex(self.audit())
        for query, field, expected in (("київ", "title", "КИІ\u0308В"), ("needle", "tags", "Needle"),
                                       ("pathmatch", "path", "Pathmatch")):
            with self.subTest(field=field):
                snippet = index.search(query).results[0]
                self.assertEqual(snippet.snippet_field, field)
                self.assertIn(expected, snippet.snippet)
                self.assertLessEqual(len(snippet.snippet), 180)
