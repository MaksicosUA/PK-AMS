import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import TextIO

from .archive import ArchiveService, RecoveryEngine, RecoveryReport
from .audit import AuditReport, AuditVault
from .config import VaultConfig
from .domain import Diagnostic, NoteSnapshot, NoteState
from .query_cli import QUERY_COMMANDS, add_query_commands, query_lines, run_query
from .repository import MarkdownRepository, ReadFailure
from .write_service import NoteWriter
from .write_storage import WriteFailure, WritePolicy


_WRITE_COMMANDS = frozenset({"create", "patch", "replace-body", "register", "archive", "restore", "recover"})
_SCOPED_COMMANDS = frozenset({"create", "archive", "recover"})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="knowledge-service", description="Read and audit a local PK & AMS Knowledge Vault")
    parser.add_argument("--vault-root", type=Path, required=True, help="Path to the Knowledge Vault")
    parser.add_argument("--obsidian-root", type=Path, help="Root for Obsidian links (defaults to the parent of the Vault)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    parser.add_argument("--write", action="store_true", help="Explicitly enable Write Mode")
    parser.add_argument("--external-writers-stopped", action="store_true",
                        help="Confirm Obsidian, sync and all other writers have been stopped")
    parser.add_argument("--lock-timeout", type=float, default=5.0, help="Maximum seconds to wait for the Vault lock")
    parser.add_argument("--scoped-writer", action="store_true",
                        help="Write without stopping Obsidian: only create and archive notes inside --scope folders")
    parser.add_argument("--scope", action="append", default=[], metavar="PATH",
                        help="Allowed <active folder>/agent-feeds[/...] folder for --scoped-writer (repeatable)")
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="Check document metadata, identifiers and local links")
    audit.add_argument("--strict", action="store_true", help="Exit 1 for warnings as well as errors")
    commands.add_parser("list", help="List paths, states and revisions")
    for name, help_text in (("get", "Read a note"), ("backlinks", "List incoming resolved links")):
        selector = commands.add_parser(name, help=help_text).add_mutually_exclusive_group(required=True)
        selector.add_argument("--path", help="POSIX path relative to the Knowledge Vault")
        selector.add_argument("--id", help="Existing registered note ID")
    create = commands.add_parser("create", help="Create a new note without overwriting any file")
    create.add_argument("--type", dest="kind", required=True, help="PK & AMS document type")
    create.add_argument("--title", required=True)
    create.add_argument("--author", default="")
    create.add_argument("--register", action="store_true", help="Assign an ID in the same operation")
    create.add_argument("--metadata", help="JSON object with editable metadata")
    _body_arguments(create, required=False)
    patch = commands.add_parser("patch", help="Update editable metadata with an expected revision")
    patch.add_argument("--changes", required=True, help="JSON object containing editable metadata")
    replace = commands.add_parser("replace-body", help="Replace the complete Markdown body")
    _body_arguments(replace, required=True)
    register = commands.add_parser("register", help="Assign a stable UUIDv4 to a valid draft")
    archive = commands.add_parser("archive", help="Move a registered note to the archive")
    archive.add_argument("--to", help="Destination under 09_archive (defaults to the source filename)")
    archive.add_argument("--reason", help="Optional archive reason")
    restore = commands.add_parser("restore", help="Restore an archived note to an explicit active path")
    restore.add_argument("--to", required=True, help="Destination in the active folder for the note type")
    for command in (create, patch, replace, register, archive, restore):
        command.add_argument("--path", required=True, help="POSIX path relative to the Knowledge Vault")
        command.add_argument("--dry-run", action="store_true", help="Validate and preview without publishing")
        if command is not create:
            command.add_argument("--expected-revision", required=True, help="SHA-256 revision from the last read")
    commands.add_parser("recovery-status", help="Inspect the pending move without writing")
    recover = commands.add_parser("recover", help="Reconcile a verified pending move")
    recover.add_argument("--dry-run", action="store_true", help="Inspect the proposed recovery without writing")
    add_query_commands(commands)
    return parser


def _body_arguments(command: argparse.ArgumentParser, *, required: bool) -> None:
    body = command.add_mutually_exclusive_group(required=required)
    body.add_argument("--body", help="Exact Markdown body text")
    body.add_argument("--body-stdin", action="store_true", help="Read the exact UTF-8 Markdown body from stdin")


def _body_input(args: argparse.Namespace, max_bytes: int) -> str | None:
    if not args.body_stdin:
        return args.body
    data = sys.stdin.buffer.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise WriteFailure("document_size", "Markdown body exceeds the configured byte limit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise WriteFailure("invalid_input", "Expected a UTF-8 Markdown body on stdin") from None


def _patch_fields(data: str) -> dict:
    def unique(items: list[tuple[str, object]]) -> dict:
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("Duplicate patch field")
        return result

    try:
        value = json.loads(data, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise WriteFailure("invalid_input", "Patch must be a valid JSON object without duplicate fields") from None
    if not isinstance(value, dict):
        raise WriteFailure("invalid_input", "Patch must be a JSON object")
    return value


def _write(args: argparse.Namespace, repository: MarkdownRepository) -> int:
    policy = WritePolicy(args.write, args.external_writers_stopped, args.lock_timeout, scopes=tuple(args.scope))
    if args.scoped_writer and args.command not in _SCOPED_COMMANDS:
        raise WriteFailure("scope_denied", f"Scoped Writer mode does not allow {args.command}")
    policy.check(args.dry_run)
    if args.command == "recover":
        return _recovery_output(RecoveryEngine(repository, policy).recover(dry_run=args.dry_run), args.json)
    if args.command in {"archive", "restore"}:
        service = ArchiveService(repository, policy)
        if args.command == "archive":
            move = service.archive_note(args.path, args.expected_revision, to=args.to, reason=args.reason,
                                        dry_run=args.dry_run)
        else:
            move = service.restore_note(args.path, args.expected_revision, to=args.to, dry_run=args.dry_run)
        if args.json:
            _json(asdict(move))
        else:
            action = "Preview" if move.dry_run else "Moved"
            print(_display(f"{action} {move.source} → {move.target} {move.revision}"))
            if move.operation_id:
                print(_display(f"Operation {move.operation_id}"))
        return 0
    writer = NoteWriter(repository, policy)
    if args.command == "create":
        result = writer.create_note(
            args.path, kind=args.kind, title=args.title, author=args.author,
            body=_body_input(args, repository.config.max_document_bytes),
            register=args.register, metadata=_patch_fields(args.metadata) if args.metadata is not None else None,
            dry_run=args.dry_run,
        )
    elif args.command == "patch":
        result = writer.patch_note(args.path, args.expected_revision, _patch_fields(args.changes), dry_run=args.dry_run)
    elif args.command == "replace-body":
        result = writer.replace_body(args.path, args.expected_revision,
                                     _body_input(args, repository.config.max_document_bytes), dry_run=args.dry_run)
    else:
        result = writer.register_note(args.path, args.expected_revision, dry_run=args.dry_run)
    if args.json:
        _json(asdict(result))
    else:
        action = "Preview" if result.dry_run else ("Saved" if result.changed else "Unchanged")
        print(_display(f"{action} {result.path} {result.revision}"))
        if result.note_id:
            print(_display(f"ID {result.note_id}"))
        _diagnostics(result.diagnostics, sys.stderr)
    return 0


def _check_scoped_flags(args: argparse.Namespace) -> None:
    if args.scope and not args.scoped_writer:
        raise WriteFailure("invalid_scope", "--scope requires --scoped-writer")
    if args.scoped_writer and not args.scope:
        raise WriteFailure("invalid_scope", "--scoped-writer requires at least one --scope")
    if args.scoped_writer and args.external_writers_stopped:
        raise WriteFailure("invalid_scope", "--scoped-writer cannot be combined with --external-writers-stopped")


def _recovery_output(result: RecoveryReport, as_json: bool) -> int:
    if as_json:
        _json({"state": result.state, "detail": result.detail, "dry_run": result.dry_run,
               "operation": result.operation.model_dump(mode="json") if result.operation else None})
    else:
        print(_display(result.state))
        if result.operation:
            print(_display(f"Operation {result.operation.operation_id} {result.operation.source} → {result.operation.target}"))
        if result.detail:
            print(_display(result.detail))
    return int(result.state not in {"clean", "completed", "cancelled"})


def _json(value: object, stream: TextIO | None = None) -> None:
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)
    print(encoded.encode("utf-8", errors="backslashreplace").decode("utf-8"), file=stream)


def _display(value: str, *, markdown: bool = False) -> str:
    return "".join(
        char if char.isprintable() or (markdown and char in "\r\n\t")
        else char.encode("unicode_escape").decode("ascii")
        for char in value
    )


def _diagnostics(items: tuple[Diagnostic, ...], stream: TextIO | None = None) -> None:
    for item in items:
        where = f"{item.path}:{item.line}" if item.line is not None else item.path
        field = f" [{item.field}]" if item.field else ""
        print(_display(f"{item.severity.value} {item.code} {where}{field} {item.message}"), file=stream)


def _entry(snapshot: NoteSnapshot) -> dict:
    note_id = snapshot.metadata.id if snapshot.metadata is not None else ""
    return {
        "path": snapshot.path,
        "state": snapshot.state.value,
        "revision": snapshot.revision,
        "id": note_id or None,
    }


def _get(snapshot: NoteSnapshot, as_json: bool) -> int:
    if as_json:
        _json({
            **_entry(snapshot),
            "metadata": snapshot.metadata.model_dump(mode="json", exclude_unset=True) if snapshot.metadata else None,
            "body": snapshot.body,
            "diagnostics": [asdict(item) for item in snapshot.diagnostics],
        })
    else:
        if snapshot.body is not None:
            sys.stdout.write(_display(snapshot.body, markdown=True))
        _diagnostics(snapshot.diagnostics, sys.stderr)
    return int(snapshot.state in {NoteState.INVALID, NoteState.UNSUPPORTED_VERSION})


def _audit(report: AuditReport, as_json: bool, strict: bool) -> int:
    if as_json:
        _json({
            "counts": report.counts,
            "notes": len(report.catalog.notes),
            "link_count": len(report.links),
            "errors": report.error_count,
            "warnings": report.warning_count,
            "id_inventory_complete": report.catalog.id_inventory_complete,
            "recovery": asdict(report.recovery) if report.recovery is not None else None,
            "diagnostics": [asdict(item) for item in report.diagnostics],
        })
    else:
        counts = ", ".join(f"{kind}={count}" for kind, count in sorted(report.counts.items())) or "none"
        print(f"Notes {len(report.catalog.notes)} ({counts}), local links {len(report.links)}")
        print(f"Errors {report.error_count}, warnings {report.warning_count}")
        _diagnostics(report.diagnostics)
    return int(bool(report.error_count or (strict and report.warning_count)))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _check_scoped_flags(args)
        knowledge = args.vault_root.expanduser().absolute()
        config = VaultConfig(knowledge, args.obsidian_root or knowledge.parent)
        repository = MarkdownRepository(config)
        if args.command == "recovery-status":
            return _recovery_output(RecoveryEngine(repository).status(), args.json)
        if args.command in _WRITE_COMMANDS:
            return _write(args, repository)
        if args.command == "get" and args.path is not None:
            return _get(repository.read_snapshot(args.path), args.json)
        report = AuditVault(repository, config.obsidian_prefix).run()
        if args.command == "audit":
            return _audit(report, args.json, args.strict)
        if args.command in QUERY_COMMANDS:
            result = run_query(args, report)
            if args.json:
                _json(asdict(result))
            else:
                for line in query_lines(result):
                    print(_display(line, markdown=True))
                _diagnostics(result.diagnostics.items, sys.stderr)
                if result.diagnostics.truncated:
                    print(f"Diagnostics truncated: {result.diagnostics.total} total; use audit for the full report.",
                          file=sys.stderr)
            return int(bool(result.diagnostics.errors))
        if args.command == "get":
            return _get(report.catalog.by_id(args.id), args.json)
        if args.command == "list":
            rows = [_entry(note) for note in report.catalog.notes.values()]
            if args.json:
                _json(rows)
            else:
                for row in rows:
                    print(_display(f"{row['state']}\t{row['path']}\t{row['revision']}", markdown=True))
        else:
            path = args.path if args.path is not None else report.catalog.by_id(args.id).path
            links = report.backlinks(path)
            if args.json:
                _json([asdict(link) for link in links])
            else:
                for link in links:
                    where = f"{link.source}:{link.line}" if link.line is not None else link.source
                    print(_display(f"{link.role.value}\t{where}\t{link.raw}", markdown=True))
        return int(bool(report.error_count))
    except (ValueError, ReadFailure) as error:
        code = error.code if isinstance(error, ReadFailure) else "invalid_config"
        details = {"error": code, "message": str(error)}
        if isinstance(error, WriteFailure):
            for field in ("path", "current_revision", "candidate_revision", "operation_id"):
                if (value := getattr(error, field)) is not None:
                    details[field] = value
        if args.json:
            _json(details, sys.stderr)
        else:
            print(_display(f"{code} {error}"), file=sys.stderr)
            for field, value in details.items():
                if field not in {"error", "message"}:
                    print(_display(f"{field} {value}"), file=sys.stderr)
        return 3 if code == "commit_unknown" else 2
