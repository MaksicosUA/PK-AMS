from datetime import date
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from knowledge_service.archive import ArchiveService, RecoveryEngine
from knowledge_service.config import VaultConfig
from knowledge_service.repository import MarkdownRepository, ReadFailure
from knowledge_service.write_service import NoteWriter
from knowledge_service.write_storage import SafeWriter, WriteFailure, WritePolicy, _rename_noreplace

from tests.test_archive import SOURCE, TARGET, fixture_repository, initialise
from tests.test_recovery import crash_worker


SCOPE = "04_research/agent-feeds/tech-radar"
ARCHIVE = "09_archive/agent-feeds/tech-radar"
TODAY = date(2026, 12, 9)


def scoped_crash_worker(root: Path, obsidian: Path, source: str, expected: str, target: str, pipe):
    """Archive in Scoped Writer mode and stop right after the destination is published."""
    repository = MarkdownRepository(VaultConfig(root, obsidian))
    service = ArchiveService(repository, WritePolicy(enabled=True, scopes=(SCOPE,)), today=lambda: TODAY)

    def published(parent, temporary, name):
        _rename_noreplace(parent, temporary, name)
        pipe.send("target_published")
        signal.pause()

    with patch("knowledge_service.write_storage._rename_noreplace", side_effect=published):
        service.archive_note(source, expected, to=target)


class ScopedWriterTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.obsidian = self.base / "Obsidian"
        self.root = self.obsidian / "KnowLedgeVault"
        for folder in (SCOPE, ARCHIVE, "04_research", "01_ideas"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        self.repo = MarkdownRepository(VaultConfig(self.root, self.obsidian))
        self.scoped = WritePolicy(enabled=True, scopes=(SCOPE,))
        self.full = WritePolicy(enabled=True, external_writers_stopped=True)
        self.writer = NoteWriter(self.repo, self.scoped, today=lambda: TODAY)
        self.archive = ArchiveService(self.repo, self.scoped, today=lambda: TODAY)

    def create(self, name="A", policy=None, folder=SCOPE):
        writer = self.writer if policy is None else NoteWriter(self.repo, policy, today=lambda: TODAY)
        return writer.create_note(f"{folder}/{name}.md", kind="research", title=name, register=True)

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "knowledge_service", "--vault-root", str(self.root),
             "--obsidian-root", str(self.obsidian), "--json", *args],
            check=False, capture_output=True, text=True,
        )

    def files(self):
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*.md"))

    def test_invalid_scopes_are_rejected(self):
        bad_scopes = [
            "04_research", "09_archive/agent-feeds", "04_research/Agent-Feeds",
            "04_research/agent-feeds/../x", "/04_research/agent-feeds",
            "04_research//agent-feeds", "", "templates/agent-feeds",
        ]
        for bad in bad_scopes:
            with self.subTest(bad=bad):
                with self.assertRaises(WriteFailure) as ctx:
                    WritePolicy(enabled=True, scopes=(bad,))
                self.assertEqual(ctx.exception.code, "invalid_scope")
        with self.assertRaises(WriteFailure) as ctx:
            WritePolicy(enabled=True, scopes=[SCOPE])
        self.assertEqual(ctx.exception.code, "invalid_scope")

    def test_scoped_create_needs_no_external_writers_flag(self):
        result = self.writer.create_note(
            f"{SCOPE}/A.md", kind="research", title="A", register=True,
            metadata={"tags": ["agent-feeds"]},
        )
        self.assertTrue(result.note_id)
        self.assertTrue((self.root / result.path).exists())

    def test_create_outside_scope_is_denied(self):
        paths = [
            "04_research/B.md", "04_research/agent-feeds/B.md",
            "04_research/Agent-Feeds/tech-radar/B.md",
            "04_research/agent-feeds/tech-radar-2/B.md",
        ]
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(WriteFailure) as ctx:
                    self.writer.create_note(path, kind="research", title="B")
                self.assertEqual(ctx.exception.code, "scope_denied")
        with self.assertRaises(WriteFailure) as ctx:
            self.writer.create_note("04_research/B.md", kind="research", title="B", dry_run=True)
        self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertEqual(self.files(), [])

    def test_create_with_dot_dot_is_rejected(self):
        with self.assertRaises(ReadFailure) as ctx:
            self.writer.create_note(f"{SCOPE}/../B.md", kind="research", title="B")
        self.assertEqual(ctx.exception.code, "unsafe_path")
        self.assertEqual(self.files(), [])

    def test_create_through_symlink_is_rejected(self):
        outside = self.base / "outside"
        outside.mkdir()
        link_path = self.root / SCOPE / "link"
        os.symlink(outside, link_path)
        try:
            with self.assertRaises(ReadFailure) as ctx:
                self.writer.create_note(f"{SCOPE}/link/D.md", kind="research", title="D")
            self.assertEqual(ctx.exception.code, "unsafe_path")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            link_path.unlink()

    def test_mutating_commands_are_denied(self):
        created = self.create()
        original_bytes = (self.root / created.path).read_bytes()
        commands = [
            lambda: self.writer.patch_note(created.path, created.revision, {"tags": ["x"]}),
            lambda: self.writer.patch_note(created.path, created.revision, {"tags": ["x"]}, dry_run=True),
            lambda: self.writer.replace_body(created.path, created.revision, "x"),
            lambda: self.writer.register_note(created.path, created.revision),
        ]
        for cmd in commands:
            with self.subTest():
                with self.assertRaises(WriteFailure) as ctx:
                    cmd()
                self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertEqual((self.root / created.path).read_bytes(), original_bytes)

    def test_restore_is_denied(self):
        with self.assertRaises(WriteFailure) as ctx:
            self.archive.restore_note(f"{ARCHIVE}/Z.md", "0" * 64, to=f"{SCOPE}/Z.md")
        self.assertEqual(ctx.exception.code, "scope_denied")

    def test_archive_requires_scoped_archive_target(self):
        created = self.create()
        targets = [None, "09_archive/A.md", "09_archive/agent-feeds-x/A.md", f"{SCOPE}/Moved.md"]
        for to in targets:
            with self.subTest(to=to):
                with self.assertRaises(WriteFailure) as ctx:
                    self.archive.archive_note(created.path, created.revision, to=to)
                self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertEqual(self.files(), [f"{SCOPE}/A.md"])

    def test_archive_source_outside_scope_is_denied(self):
        outside = self.create("X", policy=self.full, folder="04_research")
        with self.assertRaises(WriteFailure) as ctx:
            self.archive.archive_note(outside.path, outside.revision, to=f"{ARCHIVE}/X.md")
        self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertTrue((self.root / "04_research/X.md").exists())

    def test_archive_into_scoped_archive_is_allowed(self):
        created = self.create()
        moved = self.archive.archive_note(created.path, created.revision, to=f"{ARCHIVE}/A.md")
        self.assertEqual(moved.target, f"{ARCHIVE}/A.md")
        self.assertEqual(self.files(), [f"{ARCHIVE}/A.md"])

    def test_storage_backstop_denies_direct_writes(self):
        created = self.create()
        data = (self.root / created.path).read_bytes()
        storage = SafeWriter(self.repo, self.scoped)
        operations = [
            lambda s: s.publish("04_research/Y.md", data),
            lambda s: s.publish(created.path, data + b"\n", previous=s.current(created.path, created.revision)),
            lambda s: s.current(f"{ARCHIVE}/Z.md", "0" * 64, allow_archive=True),
            lambda s: s.remove_verified_move_file("01_ideas/Mine.md", None),
        ]
        for op in operations:
            with self.subTest():
                with storage.session() as session:
                    with self.assertRaises(WriteFailure) as ctx:
                        op(session)
                    self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertEqual(self.files(), [f"{SCOPE}/A.md"])
        self.assertEqual((self.root / created.path).read_bytes(), data)

    def test_normal_mode_is_unchanged(self):
        with self.assertRaises(WriteFailure) as ctx:
            NoteWriter(self.repo, WritePolicy(enabled=True), today=lambda: TODAY).create_note(
                "01_ideas/N.md", kind="idea", title="N"
            )
        self.assertEqual(ctx.exception.code, "external_writers")
        writer = NoteWriter(self.repo, self.full, today=lambda: TODAY)
        result = writer.create_note("01_ideas/N.md", kind="idea", title="N")
        writer.patch_note(result.path, result.revision, {"tags": ["x"]})

    def test_cli_scoped_flags(self):
        res = self.cli("--scope", SCOPE, "list")
        self.assertEqual(res.returncode, 2)
        self.assertEqual(json.loads(res.stderr)["error"], "invalid_scope")

        res = self.cli("--write", "--scoped-writer", "recover")
        self.assertEqual(res.returncode, 2)
        self.assertEqual(json.loads(res.stderr)["error"], "invalid_scope")

        res = self.cli("--write", "--scoped-writer", "--scope", SCOPE, "--external-writers-stopped", "recover")
        self.assertEqual(res.returncode, 2)
        self.assertEqual(json.loads(res.stderr)["error"], "invalid_scope")

        res = self.cli(
            "--write", "--scoped-writer", "--scope", SCOPE, "create",
            "--path", f"{SCOPE}/C.md", "--type", "research", "--title", "C",
            "--register", "--metadata", '{"tags": ["x"]}',
        )
        self.assertEqual(res.returncode, 0)
        stdout_data = json.loads(res.stdout)
        revision = stdout_data["revision"]

        res = self.cli(
            "--write", "--scoped-writer", "--scope", SCOPE, "patch",
            "--path", f"{SCOPE}/C.md", "--expected-revision", revision,
            "--changes", '{"tags": []}',
        )
        self.assertEqual(res.returncode, 2)
        self.assertEqual(json.loads(res.stderr)["error"], "scope_denied")

    def test_archive_keeps_basename_links(self):
        target = self.create("A")
        self.writer.create_note(
            f"{SCOPE}/B.md", kind="research", title="B", register=True,
            metadata={"related": ["[[A]]"]}, body="# B\n\nСм. [[A]]\n",
        )
        self.archive.archive_note(target.path, target.revision, to=f"{ARCHIVE}/A.md")
        result = self.cli("backlinks", "--path", f"{ARCHIVE}/A.md")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            {link["source"] for link in json.loads(result.stdout)},
            {f"{SCOPE}/B.md"},
        )
        self.assertEqual(self.files(), [f"{SCOPE}/B.md", f"{ARCHIVE}/A.md"])

    def test_archive_is_blocked_by_full_path_link(self):
        target = self.create("C")
        NoteWriter(self.repo, self.full, today=lambda: TODAY).create_note(
            "01_ideas/Mine.md", kind="idea", title="Mine",
            body=f"# Mine\n\n[[KnowLedgeVault/{SCOPE}/C]]\n",
        )
        with self.assertRaises(WriteFailure) as ctx:
            self.archive.archive_note(target.path, target.revision, to=f"{ARCHIVE}/C.md")
        self.assertEqual(ctx.exception.code, "move_link_conflict")
        self.assertEqual(self.files(), ["01_ideas/Mine.md", f"{SCOPE}/C.md"])

    def test_archive_dry_run_moves_nothing(self):
        target = self.create("D")
        preview = self.archive.archive_note(target.path, target.revision, to=f"{ARCHIVE}/D.md", dry_run=True)
        self.assertTrue(preview.dry_run)
        self.assertEqual(preview.target, f"{ARCHIVE}/D.md")
        self.assertEqual(self.files(), [f"{SCOPE}/D.md"])


    # A2-5 · concurrency and recovery while Obsidian stays open

    def crash(self, worker, before_pipe, after_pipe=()):
        """Run a writer in a forked child, wait until it publishes the destination, then SIGKILL it."""
        context = multiprocessing.get_context("fork")
        receive, send = context.Pipe(duplex=False)
        # Cleanups are registered before start(), so a failed fork still closes both pipe ends.
        self.addCleanup(receive.close)
        self.addCleanup(send.close)
        process = context.Process(target=worker, args=(*before_pipe, send, *after_pipe))
        started = False

        def cleanup():
            if started:
                if process.is_alive():
                    process.kill()
                process.join(5)
            process.close()

        self.addCleanup(cleanup)
        process.start()
        started = True
        send.close()
        try:
            self.assertTrue(receive.poll(6), "The writer did not reach the publication point")
            self.assertEqual(receive.recv(), "target_published")
        finally:
            receive.close()
        process.kill()
        process.join(5)
        self.assertEqual(process.exitcode, -signal.SIGKILL)

    def test_scoped_write_waits_for_the_vault_lock(self):
        args = ("--write", "--scoped-writer", "--scope", SCOPE, "--lock-timeout", "0.2", "create",
                "--path", f"{SCOPE}/L.md", "--type", "research", "--title", "L", "--register")
        with SafeWriter(self.repo, self.full).session():
            blocked = self.cli(*args)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertEqual(json.loads(blocked.stderr)["error"], "lock_timeout")
        self.assertEqual(self.files(), [])
        done = self.cli(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.files(), [f"{SCOPE}/L.md"])

    def test_file_created_by_obsidian_at_the_same_moment_is_never_replaced(self):
        destination = self.root / SCOPE / "Race.md"
        foreign = "# Written in Obsidian\n".encode()

        def obsidian_wins(parent, temporary, name):
            destination.write_bytes(foreign)
            _rename_noreplace(parent, temporary, name)

        with patch("knowledge_service.write_storage._rename_noreplace", side_effect=obsidian_wins):
            with self.assertRaises(WriteFailure) as failed:
                self.writer.create_note(f"{SCOPE}/Race.md", kind="research", title="Race", register=True)
        self.assertEqual(failed.exception.code, "already_exists")
        self.assertEqual(destination.read_bytes(), foreign)
        self.assertEqual([entry.name for entry in (self.root / SCOPE).iterdir()], ["Race.md"])

    def test_scoped_recover_completes_its_own_interrupted_archive(self):
        created = self.create()
        target = f"{ARCHIVE}/A.md"
        self.crash(scoped_crash_worker, (self.root, self.obsidian, created.path, created.revision, target))
        engine = RecoveryEngine(self.repo, self.scoped)
        self.assertEqual(engine.status().state, "complete_move")
        self.assertEqual(engine.recover().state, "completed")
        self.assertEqual(self.files(), [target])
        self.assertEqual(engine.recover().state, "clean")

    def test_scoped_recover_refuses_a_move_outside_its_scopes(self):
        root, raw = initialise(self.base / "foreign")
        self.crash(crash_worker, (root, sha256(raw).hexdigest(), "target_published"), ("archive",))
        repository = fixture_repository(root)
        before = {path: (root / path).read_bytes() for path in (SOURCE, TARGET)}
        scoped = WritePolicy(enabled=True, scopes=("01_ideas/agent-feeds",))
        with self.assertRaises(WriteFailure) as failed:
            RecoveryEngine(repository, scoped).recover()
        self.assertEqual(failed.exception.code, "scope_denied")
        self.assertEqual({path: (root / path).read_bytes() for path in (SOURCE, TARGET)}, before)
        normal = RecoveryEngine(repository, WritePolicy(enabled=True, external_writers_stopped=True))
        self.assertEqual(normal.status().state, "complete_move")
        self.assertEqual(normal.recover().state, "completed")


if __name__ == "__main__":
    unittest.main()
