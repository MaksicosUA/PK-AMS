from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import PurePosixPath
import stat
from typing import Literal
from uuid import uuid4

from ruamel.yaml.error import YAMLError

from .domain import ARCHIVE_FIELDS, ARCHIVE_FOLDER, NoteSnapshot, NoteState, TYPE_FOLDERS
from .journal import MoveIntent, RecoveryJournal
from .links import folded
from .move_links import verify_move_links
from .repository import FileStamp, MarkdownRepository, ReadFailure, path_parts
from .write_service import _CatalogView, _catalog, _check_id_inventory, _today
from .write_storage import CommitUnknown, CurrentFile, MovePublication, SafeWriter, WriteFailure, WritePolicy, WriteSession
from .yaml_writer import revise_document


_Action = Literal["archive", "restore"]


@dataclass(frozen=True, slots=True)
class MoveResult:
    source: str
    target: str
    note_id: str
    previous_revision: str
    revision: str
    action: _Action
    operation_id: str | None
    dry_run: bool


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    state: str
    operation: MoveIntent | None = None
    detail: str | None = None
    dry_run: bool = True
    issue_code: str | None = None


@dataclass(frozen=True, slots=True)
class _ObservedMove:
    source: CurrentFile | None
    target: CurrentFile | None
    staged: CurrentFile | None


def _digest(file: CurrentFile) -> str:
    return sha256(file.raw).hexdigest()


def _stamped(file: CurrentFile, stamp: FileStamp, revision: str) -> bool:
    return FileStamp.of(file.info) == stamp and _digest(file) == revision


def _published(file: CurrentFile, intent: MoveIntent) -> bool:
    # Rename can change ctime. Inode, mtime, permissions and the byte hash identify the published stage.
    info = file.info
    stage = intent.stage_stamp
    return ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)
            == (stage.device, stage.inode, stage.size, stage.modified_ns, 1)
            and (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid) == (intent.file_mode, intent.file_uid, intent.file_gid)
            and _digest(file) == intent.target_revision)


def _identity_check(view: _CatalogView, note_id: str, source: str, target: str, *, published: bool) -> None:
    _check_id_inventory(view)
    owners = {source, target} if published else {source}
    if set(view.catalog.ids.get(note_id, ())) != owners:
        raise WriteFailure("duplicate_id", "The note ID is not uniquely owned by this move", path=source)
    if any(path != target and folded(path) == folded(target) for path in view.inventory.entries):
        raise WriteFailure("name_collision", "Destination collides under case or Unicode normalization", path=target)


class ArchiveService:
    def __init__(
        self, repository: MarkdownRepository, policy: WritePolicy | None = None, *, today: Callable[[], date] = _today,
    ):
        self.repository = repository
        self.storage = SafeWriter(repository, policy)
        self.today = today

    def archive_note(
        self, path: str, expected_revision: str, *, to: str | None = None, reason: str | None = None,
        dry_run: bool = False,
    ) -> MoveResult:
        target = to if to is not None else f"{ARCHIVE_FOLDER}/{PurePosixPath(path).name}"
        self.storage.policy.require(path, "active")
        self.storage.policy.require(target, "archive")
        return self._move("archive", path, target, expected_revision, reason, dry_run)

    def delete_note(
        self, path: str, expected_revision: str, *, to: str | None = None, reason: str | None = None,
        dry_run: bool = False,
    ) -> MoveResult:
        return self.archive_note(path, expected_revision, to=to, reason=reason, dry_run=dry_run)

    def restore_note(self, path: str, expected_revision: str, *, to: str, dry_run: bool = False) -> MoveResult:
        self.storage.policy.refuse_scoped("restore", path)
        return self._move("restore", path, to, expected_revision, None, dry_run)

    def _move(
        self, action: _Action, source: str, target: str, revision: str, reason: str | None, dry_run: bool,
    ) -> MoveResult:
        with self.storage.session(dry_run=dry_run) as session:
            original = session.current(source, revision, allow_archive=True)
            snapshot = self.repository.decode_snapshot(source, original.raw)
            metadata = snapshot.metadata
            required = NoteState.REGISTERED if action == "archive" else NoteState.ARCHIVED
            if snapshot.state is not required or metadata is None or snapshot.body is None:
                raise WriteFailure("archive_state", f"{action} requires a {required.value} note", path=source)
            folder = ARCHIVE_FOLDER if action == "archive" else TYPE_FOLDERS[metadata.type]
            if path_parts(target)[0] != folder:
                raise WriteFailure("archive_destination", f"Destination must be under {folder}", path=target)
            session.ensure_absent(target, allow_archive=True)
            data, candidate = self._candidate(action, snapshot, original, target, reason)
            view = _catalog(session)
            if source not in view.catalog.notes or view.catalog.notes[source].revision != revision:
                raise WriteFailure("revision_conflict", "Source changed during move preflight", path=source)
            _identity_check(view, metadata.id, source, target, published=False)
            verify_move_links(session, view, source, candidate)
            operation_id = uuid4().hex if not dry_run else None
            result = MoveResult(source, target, metadata.id, revision, candidate.revision, action, operation_id, dry_run)
            if operation_id is not None:
                self._publish(session, result, original, data)
            return result

    def _candidate(
        self, action: _Action, snapshot: NoteSnapshot, original: CurrentFile, target: str, reason: str | None,
    ) -> tuple[bytes, NoteSnapshot]:
        metadata = snapshot.metadata
        body = snapshot.body
        if metadata is None or body is None:
            raise WriteFailure("archive_state", "Missing source metadata", path=snapshot.path)
        today = self.today()
        if today < metadata.updated:
            raise WriteFailure("clock_date", "Current calendar date precedes the note's updated date", path=snapshot.path)
        fields = metadata.model_dump(mode="json", exclude_unset=True)
        updates = {"updated": today.isoformat()}
        remove = frozenset()
        if action == "archive":
            updates.update(status="archived", archived_from_status=metadata.status, archived_on=today.isoformat())
            if reason is not None:
                if type(reason) is not str:
                    raise WriteFailure("invalid_input", "Archive reason must be text", path=snapshot.path)
                updates["archive_reason"] = reason
        else:
            updates["status"] = fields["archived_from_status"]
            remove = ARCHIVE_FIELDS
            fields = {key: value for key, value in fields.items() if key not in remove}
        fields.update(updates)
        try:
            data = revise_document(original.raw, fields, updates, body, remove=remove)
        except (ValueError, TypeError, YAMLError):
            raise WriteFailure("invalid_candidate", "Could not encode the candidate move", path=target) from None
        if len(data) > self.repository.config.max_document_bytes:
            raise WriteFailure("document_size", "Markdown exceeds the configured byte limit", path=target)
        candidate = self.repository.decode_snapshot(target, data)
        wanted = NoteState.ARCHIVED if action == "archive" else NoteState.REGISTERED
        if (candidate.state is not wanted or candidate.body != body or candidate.metadata is None
                or json.dumps(candidate.metadata.model_dump(mode="json", exclude_unset=True), sort_keys=True)
                != json.dumps(fields, sort_keys=True)):
            raise WriteFailure("invalid_candidate", "Moving this note would change unintended data", path=target)
        return data, candidate

    def _publish(self, session: WriteSession, move: MoveResult, original: CurrentFile, data: bytes) -> None:
        operation_id = move.operation_id
        if operation_id is None:
            raise WriteFailure("invalid_operation_id", "A real move requires an operation identifier")
        journal = RecoveryJournal(self.repository, session.root)
        info = os.fstat(session.root)
        intent: MoveIntent | None = None

        def prepare(stage: FileStamp) -> None:
            current = session.current(move.source, move.previous_revision, allow_archive=True)
            stamp = FileStamp.of(original.info)
            if FileStamp.of(current.info) != stamp:
                raise WriteFailure("path_changed", "Move source changed before the journal was prepared", path=move.source)
            nonlocal intent
            intent = MoveIntent(
                operation_id=operation_id, action=move.action, source=move.source, target=move.target,
                source_revision=move.previous_revision, target_revision=move.revision, source_stamp=stamp,
                stage_stamp=stage, vault_device=info.st_dev, vault_inode=info.st_ino, note_id=move.note_id,
                file_mode=stat.S_IMODE(original.info.st_mode), file_uid=original.info.st_uid, file_gid=original.info.st_gid,
            )
            journal.prepare(intent)

        try:
            session.publish(move.target, data, move=MovePublication(operation_id, original, prepare))
            if intent is None:
                raise CommitUnknown(move.target, move.revision, operation_id)
            report = _apply_recovery(session, journal, intent)
            if report.state != "completed":
                raise WriteFailure("recovery_required", report.detail or "The move awaits recovery",
                                   path=move.target, candidate_revision=move.revision, operation_id=operation_id)
        except CommitUnknown:
            raise
        except WriteFailure as error:
            if error.code == "recovery_required":
                raise
            if intent is not None:
                raise CommitUnknown(move.target, move.revision, operation_id) from error
            raise
        except (ReadFailure, OSError, KeyboardInterrupt) as error:
            if intent is not None:
                raise CommitUnknown(move.target, move.revision, operation_id) from error
            raise


def _classify(intent: MoveIntent, observed: _ObservedMove) -> RecoveryReport:
    source, target, staged = observed.source, observed.target, observed.staged
    if source is not None and not _stamped(source, intent.source_stamp, intent.source_revision):
        return RecoveryReport("manual_review", intent, "Source differs from its recorded bytes or identity")
    if target is not None and not _published(target, intent):
        return RecoveryReport("manual_review", intent, "Destination differs from its recorded bytes or staged identity")
    if staged is not None and not _stamped(staged, intent.stage_stamp, intent.target_revision):
        return RecoveryReport("manual_review", intent, "Staged file differs from its recorded bytes or identity")
    if source is not None and target is None:
        return RecoveryReport("cancel_pending", intent)
    if target is not None and staged is None:
        return RecoveryReport("complete_move" if source is not None else "finalize_move", intent)
    return RecoveryReport("manual_review", intent, "The available files do not match a safe recovery state")


def _inspect(session: WriteSession, intent: MoveIntent) -> tuple[RecoveryReport, _ObservedMove | None]:
    try:
        observed = _ObservedMove(
            session.inspect_move_file(intent.source),
            session.inspect_move_file(intent.target),
            session.inspect_move_file(intent.target, stage_of=intent.operation_id),
        )
        report = _classify(intent, observed)
        if report.state == "complete_move":
            view = _catalog(session)
            target = view.catalog.notes.get(intent.target)
            source = view.catalog.notes.get(intent.source)
            wanted = NoteState.ARCHIVED if intent.action == "archive" else NoteState.REGISTERED
            if (target is None or source is None or target.state is not wanted or target.revision != intent.target_revision
                    or source.revision != intent.source_revision):
                raise WriteFailure("recovery_metadata", "The current note catalog cannot confirm both move revisions")
            _identity_check(view, intent.note_id, intent.source, intent.target, published=True)
            verify_move_links(session, view, intent.source, target)
        return report, observed
    except (ReadFailure, OSError) as error:
        detail = error.code if isinstance(error, ReadFailure) else "filesystem_access"
        return RecoveryReport("manual_review", intent, f"Cannot safely reconcile files ({detail})"), None


def _apply_recovery(session: WriteSession, journal: RecoveryJournal, intent: MoveIntent) -> RecoveryReport:
    report, observed = _inspect(session, intent)
    if session.dry_run or observed is None or report.state == "manual_review":
        return report
    try:
        journal.sync_pending(intent)
        if report.state == "cancel_pending":
            if observed.staged is not None:
                session.remove_verified_move_file(intent.target, observed.staged, stage_of=intent.operation_id)
            session.sync_move_parent(intent.target)
            if ((source := session.inspect_move_file(intent.source)) is None
                    or not _stamped(source, intent.source_stamp, intent.source_revision)
                    or session.inspect_move_file(intent.target) is not None):
                raise WriteFailure("recovery_changed", "Move files changed during rollback")
            journal.finish(intent, "cancelled")
            return RecoveryReport("cancelled", intent, dry_run=False)

        session.sync_move_parent(intent.target)
        if (target := session.inspect_move_file(intent.target)) is None or not _published(target, intent):
            raise WriteFailure("recovery_changed", "Destination could not be verified after directory synchronization")
        if observed.source is not None:
            session.remove_verified_move_file(intent.source, observed.source)
        else:
            session.sync_move_parent(intent.source)
        if (session.inspect_move_file(intent.source) is not None
                or (target := session.inspect_move_file(intent.target)) is None or not _published(target, intent)):
            raise WriteFailure("recovery_changed", "Move files changed before journal completion")
        journal.finish(intent, "completed")
        return RecoveryReport("completed", intent, dry_run=False)
    except (ReadFailure, OSError, KeyboardInterrupt) as error:
        raise CommitUnknown(intent.target, intent.target_revision, intent.operation_id) from error


class RecoveryEngine:
    def __init__(self, repository: MarkdownRepository, policy: WritePolicy | None = None):
        self.storage = SafeWriter(repository, policy)
        self.repository = repository

    def status(self) -> RecoveryReport:
        return self.recover(dry_run=True)

    def recover(self, *, dry_run: bool = False) -> RecoveryReport:
        with self.storage.recovery_session(dry_run=dry_run) as session:
            journal = RecoveryJournal(self.repository, session.root)
            try:
                intent = journal.pending()
            except WriteFailure as error:
                return RecoveryReport("manual_review", detail=f"{error.code} · {error}",
                                      dry_run=dry_run, issue_code=error.code)
            if intent is None:
                return RecoveryReport("clean", dry_run=dry_run)
            policy = self.storage.policy
            if policy.scoped and not (
                intent.action == "archive" and policy.allows(path_parts(intent.source), "active")
                and policy.allows(path_parts(intent.target), "archive")
            ):
                raise WriteFailure("scope_denied", "Scoped Writer mode can only recover its own archive moves",
                                   operation_id=intent.operation_id)
            result = _apply_recovery(session, journal, intent)
            return RecoveryReport(result.state, result.operation, result.detail, dry_run, result.issue_code)
