from dataclasses import dataclass
from pathlib import PurePosixPath

from .audit import AuditReport, NoteCatalog
from .domain import ARCHIVE_FOLDER, Diagnostic, Metadata, NoteSnapshot, NoteState, NoteType, Severity
from .links import folded
from .repository import ReadFailure


MAX_LIMIT = 100
_DIAGNOSTIC_LIMIT = 100
_TRUSTED = frozenset({NoteState.REGISTERED, NoteState.DRAFT, NoteState.ARCHIVED})


def path_order(path: str) -> tuple[str, str]:
    return folded(path), path


def active_metadata(note: NoteSnapshot) -> Metadata | None:
    return note.metadata if note.state in _TRUSTED else None


def archived(note: NoteSnapshot) -> bool:
    return (note.state == NoteState.ARCHIVED or note.path.split("/", 1)[0] == ARCHIVE_FOLDER
            or (note.metadata is not None and note.metadata.status == "archived"))


def clipped(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "…" if limit else ""


@dataclass(frozen=True, slots=True)
class NoteView:
    path: str
    revision: str
    id: str | None
    title: str
    type: NoteType | None
    status: str | None
    state: NoteState

    @classmethod
    def from_note(cls, note: NoteSnapshot) -> "NoteView":
        metadata = active_metadata(note)
        return cls(
            note.path, note.revision, (metadata.id or None) if metadata else None,
            clipped(metadata.title if metadata else PurePosixPath(note.path).stem, 200),
            metadata.type if metadata else None, metadata.status if metadata else None, note.state,
        )


@dataclass(frozen=True, slots=True)
class NoteSelector:
    path: str | None = None
    id: str | None = None

    def resolve(self, catalog: NoteCatalog) -> NoteSnapshot:
        if (self.path is None) == (self.id is None):
            raise ReadFailure("invalid_selector", "Specify exactly one note path or ID")
        if self.path is not None:
            return catalog.by_path(self.path)
        return catalog.by_id(self.id)


def project_path(note: NoteSnapshot) -> str:
    metadata = active_metadata(note)
    if note.state is not NoteState.LEGACY and (metadata is None or metadata.type != "project"):
        raise ReadFailure("invalid_project", "Expected a project note or an explicitly selected legacy project path")
    return note.path


def resolve_project(catalog: NoteCatalog, reference: str) -> str:
    if reference in catalog.notes:
        owners = catalog.ids.get(reference, ())
        if owners and tuple(owners) != (reference,):
            raise ReadFailure("ambiguous_selector", "Project selector matches a path and a distinct ID")
        return project_path(catalog.by_path(reference))
    if reference in catalog.ids:
        return project_path(catalog.by_id(reference))
    raise ReadFailure("not_found", "Project selector matches neither a path nor a registered ID")


@dataclass(frozen=True, slots=True)
class DiagnosticWindow:
    items: tuple[Diagnostic, ...]
    total: int
    errors: int
    warnings: int
    truncated: bool

    @classmethod
    def from_report(cls, report: AuditReport) -> "DiagnosticWindow":
        ordered = sorted(report.diagnostics, key=lambda issue: (
            issue.severity is not Severity.ERROR, issue.code == "legacy_note",
        ))
        return cls(tuple(ordered[:_DIAGNOSTIC_LIMIT]), len(ordered), report.error_count,
                   report.warning_count, len(ordered) > _DIAGNOSTIC_LIMIT)


@dataclass(frozen=True, slots=True)
class Page:
    limit: int = 20
    offset: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_LIMIT or self.offset < 0:
            raise ReadFailure("invalid_pagination", "Limit must be 1–100 and offset cannot be negative")

    def next_offset(self, total: int) -> int | None:
        following = self.offset + self.limit
        return following if following < total else None
