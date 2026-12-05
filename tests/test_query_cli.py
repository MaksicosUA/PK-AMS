from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tests.fixtures import note, put


class QueryCliTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.obsidian = Path(temporary.name)
        self.root = self.obsidian / "KnowLedgeVault"
        self.root.mkdir()
        put(self.root, "02_projects/Main.md", note(kind="project", status="active", note_id="main"))
        raw = note(kind="task", status="todo", note_id="task", body="Пошук індексу. [[Never made]]")
        put(self.root, "03_tasks/Search.md", raw.replace(b"projects: []", b'projects: ["[[KnowLedgeVault/02_projects/Main]]"]'))
        put(self.root, "00_inbox/Legacy.md", b"waiting")

    def cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_service", "--vault-root", str(self.root),
             "--obsidian-root", str(self.obsidian), "--json", *args],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def test_all_five_cli_commands_are_read_only_and_preserve_findings(self):
        before = self.snapshot()
        search = json.loads(self.cli("--write", "search", "пошук", "--type", "task", "--project", "main",
                                     "--created-from", "2026-01-01", "--limit", "1").stdout)
        self.assertEqual(search["results"][0]["id"], "task")
        self.assertEqual(search["results"][0]["revision"], before["03_tasks/Search.md"])
        context = json.loads(self.cli("project-context", "--id", "main", "--max-chars", "15").stdout)
        self.assertEqual(context["documents"][1]["role"], "member")
        self.assertEqual(context["chars_used"], 15)
        related = json.loads(self.cli("related", "--id", "task", "--depth", "0").stdout)
        self.assertEqual(len(related["nodes"]), 1)
        self.assertEqual(related["edges"]["items"][0]["state"], "missing_link")
        graph = json.loads(self.cli("graph", "--path", "02_projects/Main.md", "--edge-limit", "1").stdout)
        self.assertEqual(graph["edges"]["unresolved_total"], 1)
        self.assertEqual(graph["edges"]["next_offset"], 1)
        orphans = json.loads(self.cli("orphans").stdout)
        self.assertEqual(orphans["results"][0]["path"], "00_inbox/Legacy.md")
        self.assertEqual(self.snapshot(), before)

    def test_argument_validation_and_damaged_metadata_remain_visible_in_json(self):
        self.assertIn("invalid_pagination", self.cli("search", "--limit", "101", code=2).stderr)
        self.assertIn("calendar date", self.cli("search", "--created-from", "20260101", code=2).stderr)
        self.assertIn("invalid_depth", self.cli("graph", "--depth", "1", code=2).stderr)
        put(self.root, "01_ideas/Corrupt.md", b"---\nmissing delimiter")
        result = json.loads(self.cli("graph", code=1).stdout)
        self.assertIn("invalid", {node["state"] for node in result["nodes"]})
        self.assertIn("frontmatter_unclosed", {issue["code"] for issue in result["diagnostics"]["items"]})
