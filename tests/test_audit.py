from collections import Counter
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from knowledge_service.audit import AuditVault
from knowledge_service.config import VaultConfig
from knowledge_service.repository import MarkdownRepository, ReadFailure

from tests.fixtures import note, put


class AuditTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        obsidian = Path(temp.name)
        self.root = obsidian / "KnowLedgeVault"
        self.root.mkdir()
        self.config = VaultConfig(self.root, obsidian)
        self.repository = MarkdownRepository(self.config)

    def audit(self):
        return AuditVault(self.repository, self.config.obsidian_prefix).run()

    def test_relationships_and_backlinks_include_legacy_sources_and_assets(self):
        idea = "01_ideas/First.md"
        project = "02_projects/PK & AMS/Опис.md"
        attachment = "attachments/example.png"
        raw = note(
            note_id="example-id",
            body=(
                "See [heading](../02_projects/PK%20%26%20AMS/%D0%9E%D0%BF%D0%B8%D1%81.md#summary)\n"
                "![[KnowLedgeVault/attachments/example.png]]\n"
                "`[[Ghost]]`\n```md\n[[Also Ghost]]\n```\n"
                "[external](https://example.test/missing)\n"
            ),
        ).replace(b"projects: []", 'projects: ["[[KnowLedgeVault/02_projects/PK & AMS/Опис]]"]'.encode())
        put(self.root, idea, raw)
        put(self.root, project, b"## Summary\n\nA [[First]] idea.\n")
        put(self.root, attachment, b"blob")
        put(self.root, "templates/example.md", b"--- intentionally excluded")
        report = self.audit()
        self.assertEqual(report.counts, {"registered": 1, "legacy": 1})
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.catalog.by_id("example-id").path, idea)
        self.assertEqual(len(report.links), 4)
        self.assertEqual({edge.role.value for edge in report.backlinks(project)}, {"projects", "body"})
        self.assertEqual(report.backlinks(idea)[0].source, project)
        self.assertEqual(report.backlinks(attachment)[0].source, idea)
        self.assertEqual({d.code for d in report.diagnostics}, {"legacy_note", "legacy_target"})
        self.assertEqual(next(edge.line for edge in report.links if edge.fragment == "summary"), 14)

    def test_reports_duplicate_ids_even_when_one_document_is_invalid_or_future(self):
        put(self.root, "01_ideas/Original.md", note(note_id="duplicated"))
        put(self.root, "01_ideas/Invalid.md", note(note_id="duplicated", status="done"))
        put(self.root, "01_ideas/Future.md", note(note_id="duplicated").replace(b'"1.0"', b'"3.0"'))
        report = self.audit()
        self.assertEqual(Counter(d.code for d in report.diagnostics)["duplicate_id"], 3)
        with self.assertRaises(ReadFailure) as failure:
            report.catalog.by_id("duplicated")
        self.assertEqual(failure.exception.code, "duplicate_id")

    def test_reports_wrong_type_missing_unsafe_and_ambiguous_links(self):
        put(self.root, "01_ideas/Duplicate.md", note())
        put(self.root, "05_knowledge/Duplicate.md", note(kind="knowledge", status="draft"))
        put(self.root, "01_ideas/Wrong.md", note())
        raw = note(kind="decision", status="proposed", body="[[Duplicate]] [escape](../../outside.md)\n").replace(
            b"projects: []",
            b'projects: ["[[KnowLedgeVault/01_ideas/Wrong]]", "[[KnowLedgeVault/02_projects/Missing]]"]',
        )
        put(self.root, "06_decisions/Decision.md", raw)
        report = self.audit()
        codes = {d.code for d in report.diagnostics}
        self.assertTrue({"wrong_target_type", "missing_link", "ambiguous_link", "link_outside_scope"} <= codes)
        self.assertEqual(report.error_count, 2)

    def test_headings_blocks_and_unverified_anchor(self):
        path = "01_ideas/Anchor.md"
        raw = note(body="# Topic Name\n\nline ^block-1\n\n[[#Topic Name]] [[#^block-1]] [bad](#absent) [[##global]]\n")
        put(self.root, path, raw)
        report = self.audit()
        self.assertEqual(len(report.backlinks(path)), 2)
        self.assertTrue({"missing_fragment", "unverified_fragment"} <= {d.code for d in report.diagnostics})

    def test_hidden_segments_cannot_resolve_after_lexical_normalization(self):
        source = "01_ideas/References.md"
        put(self.root, "01_ideas/Target.md", note())
        put(self.root, source, note(body="[local](.hidden/../Target.md)\n"))
        report = self.audit()
        self.assertEqual(report.backlinks("01_ideas/Target.md"), ())
        self.assertIn("invalid_link", {d.code for d in report.diagnostics})

    def test_detects_tree_changes_between_inventory_and_read(self):
        path = "01_ideas/Moving.md"
        original = put(self.root, path, note())
        read = self.repository.read_snapshot

        def replace_file(relative, *, expected=None):
            replacement = put(self.root, "01_ideas/replacement.tmp", note(body="# Replacement\n"))
            os.replace(replacement, original)
            return read(relative, expected=expected)

        with patch.object(self.repository, "read_snapshot", side_effect=replace_file):
            report = self.audit()
        self.assertIn("changed_during_scan", {d.code for d in report.diagnostics})
        self.assertIn("unstable_scan", {d.code for d in report.diagnostics})
        self.assertEqual(report.catalog.notes, {})

    def test_link_resolution_respects_same_root_and_reports_collisions(self):
        first = "01_ideas/Ідея.md"
        other = "01_ideas/ідея.md"
        put(self.root, first, note(body="[second](/01_ideas/ідея.md)"))
        put(self.root, other, note())
        report = AuditVault(self.repository, ()).run()
        self.assertIn("path_collision", {issue.code for issue in report.diagnostics})
        self.assertEqual(report.backlinks(other)[0].source, first)


if __name__ == "__main__":
    unittest.main()
