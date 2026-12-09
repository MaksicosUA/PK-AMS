from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tests.fixtures import note, put


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.obsidian = Path(temp.name)
        self.root = self.obsidian / "KnowLedgeVault"
        self.root.mkdir()
        self.path = "01_ideas/Ідея.md"
        self.original = note(note_id="legacy-shaped-id", body="# Ідея\n")
        put(self.root, self.path, self.original)
        put(self.root, "02_projects/Legacy.md", "[[KnowLedgeVault/01_ideas/Ідея]]\n".encode())

    def cli(self, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "knowledge_service", "--vault-root", str(self.root),
             "--obsidian-root", str(self.obsidian), "--json", *args],
            check=False, capture_output=True, text=True,
        )

    def test_audit_list_read_and_backlinks(self):
        before = {name: path.read_bytes() for path in self.root.rglob("*.md")
                  if (name := path.relative_to(self.root).as_posix())}
        result = self.cli("audit")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"], {"registered": 1, "legacy": 1})
        self.assertEqual(report["link_count"], 1)
        self.assertNotIn("# Ідея", result.stdout)
        self.assertEqual(self.cli("audit", "--strict").returncode, 1)

        listing = self.cli("list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual({row["path"] for row in json.loads(listing.stdout)}, {self.path, "02_projects/Legacy.md"})

        for selector, ref in (("--id", "legacy-shaped-id"), ("--path", self.path)):
            result = self.cli("get", selector, ref)
            self.assertEqual(result.returncode, 0, result.stderr)
            snapshot = json.loads(result.stdout)
            self.assertEqual(snapshot["body"], "# Ідея\n")
            self.assertEqual(snapshot["revision"], sha256(self.original).hexdigest())

        result = self.cli("backlinks", "--path", self.path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]["source"], "02_projects/Legacy.md")
        after = {path.relative_to(self.root).as_posix(): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_exit_codes_and_local_read_errors(self):
        put(self.root, "01_ideas/Invalid.md", note(status="bad"))
        result = self.cli("audit")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["counts"]["invalid"], 1)

        result = self.cli("get", "--path", "../outside.md")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["error"], "unsafe_path")
        self.assertEqual(result.stdout, "")

        result = self.cli("get", "--path", "01_ideas/Invalid.md")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["state"], "invalid")

    def test_phase2_cli_requires_consent_and_supports_previews_and_mutations(self):
        path = "01_ideas/New.md"
        create = ("create", "--path", path, "--type", "idea", "--title", "New")
        refused = self.cli(*create)
        self.assertEqual((refused.returncode, json.loads(refused.stderr)["error"]), (2, "read_only"))
        unconfirmed = self.cli("--write", *create)
        self.assertEqual(json.loads(unconfirmed.stderr)["error"], "external_writers")
        planned = self.cli(*create, "--dry-run")
        self.assertEqual(planned.returncode, 0, planned.stderr)
        self.assertTrue(json.loads(planned.stdout)["dry_run"])
        self.assertFalse((self.root / path).exists())

        flags = ("--write", "--external-writers-stopped")
        saved = self.cli(*flags, *create)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        revision = json.loads(saved.stdout)["revision"]
        self.assertEqual(revision, json.loads(planned.stdout)["revision"])
        patch_note = ("patch", "--path", path, "--expected-revision", revision)
        malformed = self.cli(*flags, *patch_note, "--changes", '{"title":"X","title":"Y"}')
        self.assertEqual(json.loads(malformed.stderr)["error"], "invalid_input")
        patch_result = self.cli(*flags, *patch_note, "--changes", '{"title":"Changed"}')
        self.assertEqual(patch_result.returncode, 0, patch_result.stderr)
        patched = json.loads(patch_result.stdout)["revision"]
        stale = self.cli(*flags, "register", "--path", path, "--expected-revision", revision)
        self.assertEqual(json.loads(stale.stderr)["current_revision"], patched)
        body_result = self.cli(*flags, "replace-body", "--path", path, "--expected-revision", patched,
                               "--body", "Exact body")
        self.assertEqual(body_result.returncode, 0, body_result.stderr)
        registered = self.cli(*flags, "register", "--path", path, "--expected-revision",
                              json.loads(body_result.stdout)["revision"])
        self.assertEqual(registered.returncode, 0, registered.stderr)
        result = json.loads(self.cli("get", "--id", json.loads(registered.stdout)["note_id"]).stdout)
        self.assertEqual((result["metadata"]["title"], result["body"]), ("Changed", "Exact body"))

    def test_create_with_metadata(self):
        path = "01_ideas/Нова.md"
        flags = ("--write", "--external-writers-stopped")
        result = self.cli(*flags, "create", "--path", path, "--type", "idea", "--title", "New",
                          "--metadata", '{"tags": ["cli"], "priority": "low"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        get_result = self.cli("get", "--path", path)
        self.assertEqual(get_result.returncode, 0, get_result.stderr)
        data = json.loads(get_result.stdout)
        self.assertEqual(data["metadata"]["tags"], ["cli"])
        self.assertEqual(data["metadata"]["priority"], "low")

    def test_create_metadata_rejects_bad_json(self):
        path = "01_ideas/BadJson.md"
        flags = ("--write", "--external-writers-stopped")
        for bad_meta in ('{"tags": ["a"], "tags": ["b"]}', '["tags"]', '{bad'):
            with self.subTest(meta=bad_meta):
                result = self.cli(*flags, "create", "--path", path, "--type", "idea", "--title", "X",
                                  "--metadata", bad_meta)
                self.assertEqual(result.returncode, 2, result.stderr)
                err = json.loads(result.stderr)
                self.assertEqual(err["error"], "invalid_input")
                self.assertFalse((self.root / path).exists())

    def test_create_metadata_rejects_immutable(self):
        path = "01_ideas/Immutable.md"
        flags = ("--write", "--external-writers-stopped")
        result = self.cli(*flags, "create", "--path", path, "--type", "idea", "--title", "X",
                          "--metadata", '{"id": "x"}')
        self.assertEqual(result.returncode, 2, result.stderr)
        err = json.loads(result.stderr)
        self.assertEqual(err["error"], "immutable_field")
        self.assertFalse((self.root / path).exists())


if __name__ == "__main__":
    unittest.main()
