from hashlib import sha256
import unittest

from knowledge_service.domain import NoteState
from knowledge_service.yaml_codec import YamlCodec

from tests.fixtures import note


class CodecTests(unittest.TestCase):
    def setUp(self):
        self.codec = YamlCodec()

    def test_accepts_the_nine_types_and_exact_initial_statuses(self):
        examples = {
            "idea": ("new", "priority: medium\n"),
            "project": ("planned", "target_date: null\n"),
            "task": ("todo", 'due: null\nassignee: ""\npriority: low\n'),
            "research": ("planned", 'sources: ["https://example.test/paper"]\n'),
            "knowledge": ("draft", "sources: []\n"),
            "decision": ("proposed", 'supersedes: ["[[KnowLedgeVault/06_decisions/Previous]]"]\n'),
            "experiment": ("planned", "metrics: [accuracy]\n"),
            "daily": ("open", ""),
            "inbox": ("new", ""),
        }
        for kind, (status, extra) in examples.items():
            with self.subTest(kind=kind):
                parsed = self.codec.decode("note.md", note(kind=kind, status=status, extra=extra))
                self.assertEqual(parsed.state, NoteState.DRAFT)
                self.assertEqual((parsed.metadata.type, parsed.metadata.status), (kind, status))

    def test_all_document_status_enums_are_accepted(self):
        cases = {
            "idea": ("new", "evaluating", "accepted", "rejected"),
            "project": ("planned", "active", "on_hold", "completed", "cancelled"),
            "task": ("todo", "in_progress", "blocked", "done", "cancelled"),
            "research": ("planned", "in_progress", "completed", "cancelled"),
            "knowledge": ("draft", "verified", "outdated"),
            "decision": ("proposed", "accepted", "rejected", "superseded"),
            "experiment": ("planned", "running", "completed", "cancelled"),
            "daily": ("open", "closed"),
            "inbox": ("new", "triaged"),
        }
        for kind, statuses in cases.items():
            for status in statuses:
                with self.subTest(kind=kind, status=status):
                    parsed = self.codec.decode("note.md", note(kind=kind, status=status))
                    self.assertEqual(parsed.state, NoteState.DRAFT)
                    self.assertEqual(parsed.metadata.status, status)

    def test_revision_preserves_the_original_bytes_and_body_line_endings(self):
        original = b"\xef\xbb\xbf" + note(note_id='"old id"', body="Перший\nдругий\n").replace(b"\n", b"\r\n")
        parsed = self.codec.decode("example.md", original)
        self.assertEqual(parsed.state, NoteState.REGISTERED)
        self.assertEqual(parsed.revision, sha256(original).hexdigest())
        self.assertEqual(parsed.body, "Перший\r\nдругий\r\n")
        self.assertEqual(parsed.metadata.id, "old id")

    def test_archived_metadata_preserves_type_and_checks_status_and_dates(self):
        extra = 'archived_on: "2026-01-02"\narchived_from_status: done\narchive_reason: "Complete"\n'
        original = note(kind="task", status="archived", note_id="opaque", extra=extra)
        parsed = self.codec.decode("09_archive/task.md", original)
        self.assertEqual(parsed.state, NoteState.ARCHIVED)
        self.assertEqual(parsed.metadata.type, "task")
        for broken in (
            original.replace(b"archived_from_status: done", b"archived_from_status: verified"),
            original.replace(b'archived_on: "2026-01-02"', b'archived_on: "2026-01-03"'),
            original.replace(b"id: opaque", b'id: ""'),
        ):
            self.assertEqual(self.codec.decode("09_archive/task.md", broken).state, NoteState.INVALID)

    def test_legacy_unknown_schema_and_invalid_are_distinct(self):
        legacy = self.codec.decode("plain.md", b"# Legacy\n")
        self.assertEqual(legacy.state, NoteState.LEGACY)
        no_version = self.codec.decode("older.md", b"---\ncustom: old\n---\nLegacy")
        self.assertEqual(no_version.state, NoteState.LEGACY)
        future = self.codec.decode("future.md", note(note_id="reused").replace(b'"1.0"', b'"2.0"'))
        self.assertEqual(future.state, NoteState.UNSUPPORTED_VERSION)
        self.assertEqual(future.id_hint, "reused")
        self.assertEqual(self.codec.decode("wrong.md", note().replace(b'"1.0"', b"1.0")).state, NoteState.INVALID)

    def test_rejects_yaml_features_and_bad_scalar_shapes(self):
        mutations = {
            "duplicate": (b"tags: []", b"tags: []\ntags: []"),
            "nested duplicate": (b"tags: []", b"tags: []\ncustom: {x: 1, x: 2}"),
            "anchor": (b"tags: []", b"tags: &tags []"),
            "alias": (b"tags: []", b"tags: *tags"),
            "explicit tag": (b"tags: []", b"tags: !unknown []"),
            "merge": (b"tags: []", b"tags: []\n<<: {other: 1}"),
            "non-string mapping key": (b"tags: []", b"tags: []\ntrue: 1"),
            "scalar for list": (b"tags: []", b"tags: work"),
            "hash-prefixed tag": (b"tags: []", b'tags: ["#work"]'),
            "non-finite extra": (b"tags: []", b"tags: []\ncustom: .nan"),
            "impossible calendar date": (b'"2026-01-01"', b'"2026-02-30"'),
            "timestamp": (b'"2026-01-01"', b"2026-01-01T10:00:00"),
            "backwards date": (b'"2026-01-02"', b'"2025-01-02"'),
            "wrong status": (b"status: new", b"status: done"),
            "missing field": (b'author: ""\n', b""),
            "bad structured link": (b"projects: []", b'projects: ["https://example.test"]'),
            "unexpanded token": (b'"Synthetic note"', b'"{{title}}"'),
        }
        for label, (old, new) in mutations.items():
            with self.subTest(label=label):
                parsed = self.codec.decode("note.md", note(note_id="stable").replace(old, new))
                self.assertEqual(parsed.state, NoteState.INVALID)
                self.assertTrue(parsed.diagnostics)

    def test_unknown_values_and_absent_versus_null_are_retained(self):
        parsed = self.codec.decode(
            "project.md", note(kind="project", status="planned", extra="target_date: null\ncustom: {owner: squad}\n")
        )
        self.assertEqual(parsed.metadata.model_dump(exclude_unset=True)["target_date"], None)
        self.assertEqual(parsed.metadata.model_extra, {"custom": {"owner": "squad"}})
        without_date = self.codec.decode("project.md", note(kind="project", status="planned"))
        self.assertNotIn("target_date", without_date.metadata.model_dump(exclude_unset=True))
        null_priority = self.codec.decode("idea.md", note(extra="priority: null\n"))
        self.assertEqual(null_priority.state, NoteState.INVALID)
        stray_priority = self.codec.decode("project.md", note(kind="project", status="planned", extra="priority: high\n"))
        self.assertEqual(stray_priority.state, NoteState.INVALID)

    def test_invalid_mapping_reserves_only_an_unambiguous_scalar_id(self):
        bad_extra = self.codec.decode("bad.md", note(note_id="stable", extra="custom: {x: 1, x: 2}\n"))
        self.assertEqual(bad_extra.state, NoteState.INVALID)
        self.assertEqual(bad_extra.id_hint, "stable")
        bad_id = self.codec.decode("bad-id.md", note(note_id="stable", extra="id: other\n"))
        self.assertEqual(bad_id.state, NoteState.INVALID)
        self.assertIsNone(bad_id.id_hint)

    def test_warns_for_exact_unquoted_date(self):
        parsed = self.codec.decode("note.md", note().replace(b'"2026-01-01"', b"2026-01-01"))
        marker = next(item for item in parsed.diagnostics if item.code == "noncanonical_date")
        self.assertEqual((parsed.state, marker.field, marker.line), (NoteState.DRAFT, "created", 7))

    def test_bounds_and_malformed_frontmatter(self):
        shallow = YamlCodec(max_frontmatter_bytes=1024, max_depth=3, max_nodes=50)
        for original in (
            b"---\nid: no closing line\n",
            b"---\n---\n# Empty block",
            b"---\n[not, a, mapping]\n---\n",
            b"---\n%YAML 1.1\n---\nx: y\n...\n---\n",
            note(extra=f"custom: {'x' * 1500}\n"),
            note(extra="custom: [[[[[[true]]]]]]\n"),
            note(extra="custom: [" + ", ".join(["1"] * 70) + "]\n"),
            b"\xffbroken",
        ):
            with self.subTest(original=original[:50]):
                self.assertEqual(shallow.decode("note.md", original).state, NoteState.INVALID)


if __name__ == "__main__":
    unittest.main()
