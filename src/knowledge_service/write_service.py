from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
import json
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from ruamel.yaml.error import YAMLError

from .audit import NoteCatalog, assess_link
from .domain import Diagnostic, NoteSnapshot, NoteState, Severity, STATUSES, TYPE_FIELDS, TYPE_FOLDERS
from .links import LinkResolver, metadata_mentions, parse_body
from .move_links import verify_create_links
from .repository import Inventory, MarkdownRepository, ReadFailure, path_parts
from .write_storage import CurrentFile, SafeWriter, WriteFailure, WritePolicy, WriteSession
from .yaml_writer import create_document, revise_document


_ACTIVE = {NoteState.DRAFT, NoteState.REGISTERED}
_EDITABLE = frozenset({"title", "author", "status", "tags", "projects", "related"}) | TYPE_FIELDS
_DEFAULTS = {
    "idea": {"priority": "medium"},
    "project": {"target_date": None},
    "task": {"priority": "medium", "due": None, "assignee": ""},
    "research": {"sources": []},
    "knowledge": {"sources": []},
    "decision": {"decided_on": None, "supersedes": []},
    "experiment": {"metrics": []},
}
def _today() -> date:
    return datetime.now(ZoneInfo("Europe/Berlin")).date()


@dataclass(frozen=True, slots=True)
class WriteResult:
    path: str
    previous_revision: str | None
    revision: str
    note_id: str | None
    changed: bool
    dry_run: bool
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class _CatalogView:
    catalog: NoteCatalog
    inventory: Inventory


def _catalog(session: WriteSession) -> _CatalogView:
    inventory = session.inventory()
    if any(issue.severity is Severity.ERROR for issue in inventory.diagnostics):
        raise WriteFailure("incomplete_inventory", "The Vault cannot be fully inspected for this write")
    notes = {}
    for path in inventory.note_paths:
        try:
            notes[path] = session.read_from_inventory(path, inventory.entries[path])
        except (ReadFailure, OSError):
            raise WriteFailure("incomplete_inventory", "A note became unreadable during the write preflight",
                               path=path) from None
    if inventory != session.inventory():
        raise WriteFailure("unstable_scan", "The Vault changed during the write preflight")
    return _CatalogView(NoteCatalog(notes), inventory)


def _check_id_inventory(view: _CatalogView) -> None:
    if not view.catalog.id_inventory_complete:
        raise WriteFailure("id_inventory_unknown", "The Vault could not verify ID uniqueness")


def _check_owner(view: _CatalogView, snapshot: NoteSnapshot) -> None:
    _check_id_inventory(view)
    if view.catalog.ids.get(snapshot.id_hint) != (snapshot.path,):
        raise WriteFailure("duplicate_id", "The note is not the unique owner of its ID", path=snapshot.path)


def _allowed_value(value: object) -> bool:
    return (value is None or type(value) is str
            or (type(value) is list and all(type(item) is str for item in value)))


class NoteWriter:
    """Phase 2 single-file commands, guarded by a Vault-wide write session."""

    def __init__(
        self, repository: MarkdownRepository, policy: WritePolicy | None = None,
        *, today: Callable[[], date] = _today, new_uuid: Callable[[], UUID] = uuid4,
    ):
        self.repository = repository
        self.storage = SafeWriter(repository, policy)
        self.today = today
        self.new_uuid = new_uuid

    def create_note(
        self, path: str, *, kind: str, title: str, body: str | None = None, author: str = "",
        register: bool = False, metadata: Mapping[str, object] | None = None, dry_run: bool = False,
    ) -> WriteResult:
        self.storage.policy.require(path, "active")
        with self.storage.session(dry_run=dry_run) as session:
            if kind not in TYPE_FOLDERS or path_parts(path)[0] != TYPE_FOLDERS[kind]:
                raise WriteFailure("type_folder", "New notes must be created in the folder for their type", path=path)
            session.ensure_absent(path)
            if type(title) is not str or type(author) is not str or (body is not None and type(body) is not str):
                raise WriteFailure("invalid_input", "Title, author and body must be text", path=path)
            if metadata is not None:
                if not isinstance(metadata, Mapping):
                    raise WriteFailure("invalid_input", "Metadata must be an object", path=path)
                metadata = dict(metadata)
                if any(
                    type(key) is not str or key not in _EDITABLE or key in ("title", "author")
                    for key in metadata
                ):
                    raise WriteFailure(
                        "immutable_field", "Metadata can only set declared, editable note fields", path=path,
                    )
                if metadata.get("status") == "archived":
                    raise WriteFailure(
                        "archive_out_of_scope", "Archive status is unavailable for new notes", path=path,
                    )
                if any(not _allowed_value(value) for value in metadata.values()):
                    raise WriteFailure(
                        "invalid_input", "Metadata values must be strings, lists of strings, or null", path=path,
                    )
            view = _catalog(session)
            note_id = self._new_id(view) if register else ""
            today = self.today().isoformat()
            fields = {
                "schema_version": "1.0", "id": note_id, "type": kind, "title": title,
                "status": STATUSES[kind][0], "created": today, "updated": today, "author": author,
                "projects": [], "related": [], "tags": [], **_DEFAULTS.get(kind, {}),
            }
            if metadata is not None:
                fields = {**fields, **metadata}
            body = f"# {title}\n" if body is None else body
            return self._finish(session, path, fields, body, view=view)

    def patch_note(
        self, path: str, expected_revision: str, changes: Mapping[str, object], *, dry_run: bool = False,
    ) -> WriteResult:
        self.storage.policy.refuse_scoped("patch", path)
        with self.storage.session(dry_run=dry_run) as session:
            origin, snapshot = self._read(session, path, expected_revision)
            fields = self._fields(snapshot)
            if not isinstance(changes, Mapping):
                raise WriteFailure("invalid_input", "Patch must be an object", path=path)
            changes = dict(changes)
            if any(type(key) is not str or key not in _EDITABLE for key in changes):
                raise WriteFailure("immutable_field", "Patch can only change declared, editable note fields", path=path)
            if changes.get("status") == "archived":
                raise WriteFailure("archive_out_of_scope", "Archive status is unavailable in Phase 2", path=path)
            if any(not _allowed_value(value) for value in changes.values()):
                raise WriteFailure("invalid_input", "Patch values must be strings, lists of strings, or null", path=path)
            updates = {key: value for key, value in changes.items() if key not in fields or value != fields[key]}
            if not updates:
                return self._result(session, snapshot, snapshot, False)
            return self._update(session, snapshot, origin, fields, updates, snapshot.body)

    def replace_body(
        self, path: str, expected_revision: str, body: str, *, dry_run: bool = False,
    ) -> WriteResult:
        self.storage.policy.refuse_scoped("replace-body", path)
        with self.storage.session(dry_run=dry_run) as session:
            origin, snapshot = self._read(session, path, expected_revision)
            if type(body) is not str:
                raise WriteFailure("invalid_input", "Markdown body must be text", path=path)
            if body == snapshot.body:
                return self._result(session, snapshot, snapshot, False)
            return self._update(session, snapshot, origin, self._fields(snapshot), {}, body)

    def register_note(self, path: str, expected_revision: str, *, dry_run: bool = False) -> WriteResult:
        self.storage.policy.refuse_scoped("register", path)
        with self.storage.session(dry_run=dry_run) as session:
            origin, snapshot = self._read(session, path, expected_revision)
            fields = self._fields(snapshot)
            view = _catalog(session)
            _check_id_inventory(view)
            if path not in view.catalog.notes or view.catalog.notes[path].revision != expected_revision:
                raise WriteFailure("unstable_scan", "The registration target changed during the inventory", path=path)
            if fields["id"]:
                _check_owner(view, snapshot)
                return self._result(session, snapshot, snapshot, False)
            return self._update(session, snapshot, origin, fields, {"id": self._new_id(view)}, snapshot.body, view=view)

    def _new_id(self, view: _CatalogView) -> str:
        _check_id_inventory(view)
        for _ in range(16):
            candidate = self.new_uuid()
            if not isinstance(candidate, UUID) or candidate.version != 4:
                raise WriteFailure("id_generator", "The configured ID generator did not return UUIDv4")
            if str(candidate) not in view.catalog.ids:
                return str(candidate)
        raise WriteFailure("id_collision", "Could not find an unused UUIDv4 within the retry limit")

    def _read(self, session: WriteSession, path: str, expected_revision: str) -> tuple[CurrentFile, NoteSnapshot]:
        original = session.current(path, expected_revision)
        snapshot = self.repository.decode_snapshot(path, original.raw)
        if snapshot.state not in _ACTIVE or snapshot.metadata is None or snapshot.body is None:
            raise WriteFailure("write_state", "Only active notes with valid YAML 1.0 can be changed", path=path)
        return original, snapshot

    @staticmethod
    def _fields(snapshot: NoteSnapshot) -> dict:
        if snapshot.metadata is None:
            raise WriteFailure("write_state", "Expected validated note metadata", path=snapshot.path)
        return snapshot.metadata.model_dump(mode="json", exclude_unset=True)

    def _update(
        self, session: WriteSession, snapshot: NoteSnapshot, original: CurrentFile,
        fields: dict, updates: dict, body: str, *, view: _CatalogView | None = None,
    ) -> WriteResult:
        if snapshot.state is NoteState.REGISTERED:
            view = view if view is not None else _catalog(session)
            _check_owner(view, snapshot)
        today = self.today().isoformat()
        if today < fields["updated"]:
            raise WriteFailure("clock_date", "Current calendar date precedes the note's updated date", path=snapshot.path)
        if today != fields["updated"]:
            updates = {**updates, "updated": today}
        return self._finish(session, snapshot.path, {**fields, **updates}, body,
                            previous=snapshot, original=original, updates=updates, view=view)

    def _finish(
        self, session: WriteSession, path: str, fields: dict, body: str,
        *, previous: NoteSnapshot | None = None, original: CurrentFile | None = None,
        updates: dict | None = None, view: _CatalogView | None = None,
    ) -> WriteResult:
        try:
            data = (create_document(fields, body) if original is None
                    else revise_document(original.raw, fields, updates or {}, body))
        except (ValueError, TypeError, YAMLError):
            raise WriteFailure("invalid_input", "Could not encode the candidate Markdown", path=path) from None
        if len(data) > self.repository.config.max_document_bytes:
            raise WriteFailure("document_size", "Markdown exceeds the configured byte limit", path=path)
        candidate = self.repository.decode_snapshot(path, data)
        if candidate.state not in _ACTIVE:
            problem = next((d for d in candidate.diagnostics if d.severity is Severity.ERROR), None)
            message = f"{problem.field or 'YAML'} · {problem.message}" if problem else "Expected an active note"
            raise WriteFailure("invalid_candidate", message, path=path)
        if (candidate.body != body
                or json.dumps(self._fields(candidate), sort_keys=True) != json.dumps(fields, sort_keys=True)):
            raise WriteFailure("roundtrip_mismatch", "Candidate Markdown would change unintended data", path=path)
        if previous is None:
            view = view if view is not None else _catalog(session)
            verify_create_links(session, view, candidate)
        link_diagnostics = self._validate_links(session, candidate, previous, view)
        if not session.dry_run:
            session.publish(path, data, previous=original)
        return self._result(session, candidate, previous, True, link_diagnostics)

    def _validate_links(
        self, session: WriteSession, candidate: NoteSnapshot, previous: NoteSnapshot | None,
        view: _CatalogView | None,
    ) -> tuple[Diagnostic, ...]:
        existing = Counter((item.role, item.raw) for item in metadata_mentions(previous)) if previous else Counter()
        added = []
        for mention in metadata_mentions(candidate):
            key = (mention.role, mention.raw)
            if existing[key]:
                existing[key] -= 1
            else:
                added.append(mention)
        if not added:
            return ()
        view = view if view is not None else _catalog(session)
        catalog = NoteCatalog({**view.catalog.notes, candidate.path: candidate})
        bodies = {path: parse_body(note) for path, note in catalog.notes.items() if note.body is not None}
        prefix = self.repository.config.obsidian_prefix
        resolver = LinkResolver(set(view.inventory.entries) | {candidate.path}, bodies, prefix)
        diagnostics = []
        for mention in added:
            edge = resolver.resolve(candidate.path, mention)
            if edge is None:
                raise WriteFailure("invalid_link", "Structured links must reference a local note", path=candidate.path)
            _, issues = assess_link(catalog, edge, mention, prefix)
            for issue in issues:
                if issue.severity is Severity.ERROR:
                    raise WriteFailure(issue.code, issue.message, path=candidate.path)
                diagnostics.append(issue)
        return tuple(diagnostics)

    @staticmethod
    def _result(
        session: WriteSession, snapshot: NoteSnapshot, previous: NoteSnapshot | None, changed: bool,
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> WriteResult:
        return WriteResult(snapshot.path, previous.revision if previous else None, snapshot.revision,
                           snapshot.id_hint, changed, session.dry_run, (*snapshot.diagnostics, *diagnostics))
