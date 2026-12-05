from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from knowledge_service.audit import AuditVault
from knowledge_service.config import VaultConfig
from knowledge_service.knowledge_graph import EdgeWindow, KnowledgeGraph
from knowledge_service.query_types import NoteSelector, Page
from knowledge_service.repository import MarkdownRepository, ReadFailure

from tests.fixtures import note, put


class GraphTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.obsidian = Path(temporary.name)
        self.root = self.obsidian / "KnowLedgeVault"
        self.root.mkdir()

    def graph(self):
        repository = MarkdownRepository(VaultConfig(self.root, self.obsidian))
        return KnowledgeGraph(AuditVault(repository, repository.config.obsidian_prefix).run())

    def test_bidirectional_cycles_depth_and_node_limit(self):
        put(self.root, "01_ideas/A.md", b"[[B]]")
        put(self.root, "01_ideas/B.md", b"[[C]]")
        put(self.root, "01_ideas/C.md", b"[[A]] [[D]]")
        put(self.root, "01_ideas/D.md", b"End")
        graph = self.graph()
        seed = NoteSelector(path="01_ideas/A.md")
        direct = graph.get_related_notes(seed)
        self.assertEqual([(n.path[-4], n.distance) for n in direct.nodes], [("A", 0), ("B", 1), ("C", 1)])
        wide = graph.get_knowledge_graph(seed, depth=8)
        self.assertEqual([(n.path[-4], n.distance) for n in wide.nodes], [("A", 0), ("B", 1), ("C", 1), ("D", 2)])
        self.assertEqual(len({n.path for n in wide.nodes}), len(wide.nodes))
        limited = graph.get_knowledge_graph(seed, depth=8, limit=2)
        self.assertTrue(limited.node_limit_reached)
        self.assertEqual(len(limited.nodes), 2)
        for action in (lambda: graph.get_knowledge_graph(seed, depth=9),
                       lambda: graph.get_related_notes(seed, depth=-1), lambda: graph.get_knowledge_graph(limit=101)):
            with self.subTest(action=action), self.assertRaises(ReadFailure):
                action()

    def test_project_context_prioritizes_members_and_enforces_excerpt_budget(self):
        project = "02_projects/Main.md"
        put(self.root, project, note(kind="project", status="active", note_id="project-id", body="p" * 600))
        raw = note(kind="task", status="todo", body="t" * 400).replace(
            b"projects: []", b'projects: ["[[KnowLedgeVault/02_projects/Main]]"]',
        )
        put(self.root, "03_tasks/Member.md", raw)
        put(self.root, "01_ideas/Earlier.md", b"[[Main]]")
        put(self.root, "03_tasks/Unrelated.md", b"Unrelated document")
        result = self.graph().get_project_context(NoteSelector(id="project-id"), max_chars=230)
        self.assertEqual([entry.role for entry in result.documents], ["project", "member", "linked"])
        self.assertEqual(result.documents[1].node.path, "03_tasks/Member.md")
        self.assertEqual(sum(len(entry.excerpt) for entry in result.documents), 230)
        self.assertTrue(result.context_truncated)
        with self.assertRaises(ReadFailure):
            self.graph().get_project_context(NoteSelector(path="03_tasks/Member.md"))

    def test_archive_references_and_unresolved_links_are_reported_without_indexing_assets(self):
        source = "01_ideas/Seed.md"
        put(self.root, source, b"[[Missing]] [[Duplicate]] [[Bad]] ![[picture.png]] [[Old]]")
        put(self.root, "01_ideas/Duplicate.md", b"first")
        put(self.root, "02_projects/Duplicate.md", b"second")
        put(self.root, "01_ideas/Bad.md", b"---\nunterminated")
        put(self.root, "attachments/picture.png", b"PNG")
        put(self.root, "09_archive/Old.md", note(
            note_id="old-id", status="archived", extra='archived_on: "2026-01-02"\narchived_from_status: new\n',
        ))
        graph = self.graph()
        view = graph.get_knowledge_graph(NoteSelector(path=source), edge_window=EdgeWindow(2))
        self.assertEqual({edge.state.value for edge in view.edges.items}, {"ambiguous_link", "missing_link"})
        self.assertEqual((view.edges.total, view.edges.unresolved_total, view.edges.next_offset), (5, 2, 2))
        complete = graph.get_knowledge_graph(NoteSelector(path=source))
        self.assertEqual({n.path for n in complete.nodes}, {source, "01_ideas/Bad.md"})
        self.assertIn("invalid", {n.state.value for n in complete.nodes})
        kinds = {edge.target_kind for edge in complete.edges.items}
        self.assertTrue({"reference_file", "archived_note", "unresolved"} <= kinds)
        self.assertIn("frontmatter_unclosed", {issue.code for issue in complete.diagnostics.items})
        with self.assertRaises(ReadFailure):
            graph.get_related_notes(NoteSelector(id="old-id"))
        included = graph.get_related_notes(NoteSelector(path=source), include_archived=True)
        self.assertIn("09_archive/Old.md", {n.path for n in included.nodes})

    def test_orphans_exclude_self_edges_and_assets_but_keep_unresolved_as_evidence(self):
        put(self.root, "01_ideas/Isolated.md", b"[[Isolated]] [[Not here]] ![[image.png]]")
        put(self.root, "01_ideas/Paired.md", b"[[Neighbor]]")
        put(self.root, "01_ideas/Neighbor.md", b"Found through an inbound link")
        put(self.root, "01_ideas/Zero.md", b"no links")
        put(self.root, "attachments/image.png", b"PNG")
        put(self.root, "09_archive/Archived legacy.md", b"No links")
        graph = self.graph()
        first = graph.find_orphan_notes(page=Page(1))
        self.assertEqual([n.path for n in first.results], ["01_ideas/Isolated.md"])
        self.assertEqual((first.total, first.next_offset, first.edges.unresolved_total), (2, 1, 1))
        self.assertEqual(graph.find_orphan_notes(page=Page(1, 1)).results[0].path, "01_ideas/Zero.md")
        self.assertEqual(graph.find_orphan_notes(include_archived=True).total, 3)
