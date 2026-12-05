from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from types import MappingProxyType

from .domain import Diagnostic, NoteSnapshot, NoteState, NoteType, Severity
from .links import LinkEdge, LinkResolver, LinkRole, LinkState, LinkValidity, Mention, folded, metadata_mentions, parse_body
from .repository import MarkdownRepository, NoteRepository, ReadFailure, path_parts


_EXPECTED_TYPES = {LinkRole.PROJECTS: "project", LinkRole.SUPERSEDES: "decision"}
_STRUCTURED_ROLES = frozenset({LinkRole.PROJECTS, LinkRole.RELATED, LinkRole.SUPERSEDES})
_LINK_MESSAGES = {
    LinkState.MISSING: "Local link target is missing",
    LinkState.AMBIGUOUS: "Local link matches multiple targets",
    LinkState.OUTSIDE_SCOPE: "Link leaves the configured Knowledge Vault",
    LinkState.INVALID: "Local link has an invalid path",
    LinkState.MISSING_FRAGMENT: "Target exists, but the linked heading or block was not found",
    LinkState.UNVERIFIED_FRAGMENT: "Could not verify this link fragment",
}


def _copy_snapshot(note: NoteSnapshot) -> NoteSnapshot:
    if note.metadata is None:
        return note
    return replace(note, metadata=note.metadata.model_copy(deep=True))


@dataclass(frozen=True, slots=True, eq=False)
class _CatalogNotes(Mapping[str, NoteSnapshot]):
    """Present read-only keys and detach mutable metadata on lookup."""

    _snapshots: Mapping[str, NoteSnapshot]

    def __getitem__(self, path: str) -> NoteSnapshot:
        return _copy_snapshot(self._snapshots[path])

    def __iter__(self) -> Iterator[str]:
        return iter(self._snapshots)

    def __len__(self) -> int:
        return len(self._snapshots)

    def __contains__(self, path: object) -> bool:
        return path in self._snapshots


_ID_STATES = frozenset({NoteState.REGISTERED, NoteState.ARCHIVED})
_UNTRUSTED_SCHEMA_STATES = frozenset({NoteState.INVALID, NoteState.UNSUPPORTED_VERSION})
_STRUCTURED_SOURCE_STATES = _ID_STATES | {NoteState.DRAFT}


@dataclass(frozen=True, slots=True, init=False)
class NoteCatalog:
    _notes: _CatalogNotes
    ids: Mapping[str, tuple[str, ...]]
    id_inventory_complete: bool

    def __init__(self, notes: Mapping[str, NoteSnapshot], *, inventory_complete: bool = True):
        snapshots = {}
        owners: dict[str, list[str]] = defaultdict(list)
        for path, original in notes.items():
            note = _copy_snapshot(original)
            metadata_id = (note.metadata.id or None) if note.metadata is not None else None
            if (path != note.path or (note.metadata is not None and metadata_id != note.id_hint)
                    or (note.state in _ID_STATES and metadata_id is None)):
                raise ReadFailure("catalog_identity_mismatch", "The note snapshot disagrees with its catalog identity")
            snapshots[path] = note
            if note.id_hint is None and note.state in _UNTRUSTED_SCHEMA_STATES:
                inventory_complete = False
            if note.id_hint is not None:
                owners[note.id_hint].append(path)

        object.__setattr__(self, "_notes", _CatalogNotes(MappingProxyType(snapshots)))
        object.__setattr__(self, "ids", MappingProxyType({key: tuple(paths) for key, paths in owners.items()}))
        object.__setattr__(self, "id_inventory_complete", inventory_complete)

    @property
    def notes(self) -> Mapping[str, NoteSnapshot]:
        return self._notes

    def _link_endpoint(self, path: str) -> tuple[NoteState, NoteType | None] | None:
        # Link validation needs scalars only. Avoid copying metadata for every reference.
        note = self._notes._snapshots.get(path)
        if note is None:
            return None
        return note.state, note.metadata.type if note.metadata is not None else None

    def by_id(self, note_id: str) -> NoteSnapshot:
        owners = self.ids.get(note_id, ())
        if len(owners) > 1:
            raise ReadFailure("duplicate_id", "More than one document claims this ID")
        if not self.id_inventory_complete:
            raise ReadFailure("id_inventory_unknown", "The Vault could not verify ID uniqueness")
        if not owners:
            raise ReadFailure("not_found", "No document claims this ID")
        note = self.notes[owners[0]]
        if note.state not in _ID_STATES or note.metadata is None or note.metadata.id != note_id:
            raise ReadFailure("invalid_id_owner", "This ID belongs to a document without valid registered metadata")
        return note

    def by_path(self, path: str) -> NoteSnapshot:
        path_parts(path)
        if path not in self.notes:
            raise ReadFailure("not_found", "Path is absent from the readable note catalog")
        return self.notes[path]


@dataclass(frozen=True, slots=True)
class RecoveryAudit:
    state: str
    issue_code: str | None = None


def _recovery_audit(repository: MarkdownRepository) -> RecoveryAudit:
    from .archive import RecoveryEngine

    try:
        report = RecoveryEngine(repository).status()
    except ReadFailure:
        return RecoveryAudit("unavailable", "recovery_check_unavailable")
    if report.state == "clean":
        return RecoveryAudit("clean")
    return RecoveryAudit(report.state, report.issue_code or "recovery_pending")


@dataclass(frozen=True, slots=True)
class AuditReport:
    catalog: NoteCatalog
    paths: frozenset[str]
    links: tuple[LinkEdge, ...]
    diagnostics: tuple[Diagnostic, ...]
    unreadable_paths: frozenset[str] = frozenset()
    recovery: RecoveryAudit | None = None

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(note.state.value for note in self.catalog.notes.values()))

    @property
    def error_count(self) -> int:
        return sum(issue.severity is Severity.ERROR for issue in self.diagnostics)

    @property
    def warning_count(self) -> int:
        return sum(issue.severity is Severity.WARNING for issue in self.diagnostics)

    def backlinks(self, path: str) -> tuple[LinkEdge, ...]:
        path_parts(path)
        if path not in self.paths:
            raise ReadFailure("not_found", "Backlink target is absent from the readable inventory")
        return self.backlink_index().get(path, ())

    def backlink_index(self) -> dict[str, tuple[LinkEdge, ...]]:
        index: dict[str, list[LinkEdge]] = defaultdict(list)
        for link in self.links:
            if link.traversable and link.target is not None:
                index[link.target].append(link)
        return {path: tuple(edges) for path, edges in index.items()}


class AuditVault:
    def __init__(
        self, repository: NoteRepository, obsidian_prefix: tuple[str, ...],
        *, recovery_check: Callable[[], RecoveryAudit] | None = None,
    ):
        self.repository = repository
        self.prefix = obsidian_prefix
        self.recovery_check = recovery_check

    def _check_recovery(self) -> RecoveryAudit | None:
        if self.recovery_check is not None:
            return self.recovery_check()
        if isinstance(self.repository, MarkdownRepository):
            return _recovery_audit(self.repository)
        return None

    def run(self) -> AuditReport:
        inventory = self.repository.inventory()
        diagnostics = list(inventory.diagnostics)
        notes: dict[str, NoteSnapshot] = {}
        for path in inventory.note_paths:
            try:
                note = self.repository.read_snapshot(path, expected=inventory.entries[path])
            except ReadFailure as error:
                diagnostics.append(Diagnostic(error.code, Severity.ERROR, path, str(error)))
            else:
                notes[path] = note
                diagnostics.extend(note.diagnostics)

        recovery = self._check_recovery()
        if recovery is not None and recovery.state != "clean":
            message = ("Could not check the recovery journal" if recovery.state == "unavailable"
                       else "Recovery needs attention; use recovery-status")
            diagnostics.append(Diagnostic(recovery.issue_code or "recovery_pending", Severity.ERROR, ".", message))
        after = self.repository.inventory()
        if inventory != after:
            diagnostics.append(Diagnostic("unstable_scan", Severity.WARNING, ".",
                                          "Vault inventory changed during the audit; repeat to confirm the result"))
        diagnostics.extend(after.diagnostics)

        unreadable = frozenset(inventory.note_paths) - notes.keys()
        catalog = NoteCatalog(notes, inventory_complete=(
            inventory == after and not unreadable
            and not any(issue.severity is Severity.ERROR for issue in inventory.diagnostics)
            and (recovery is None or recovery.state == "clean")
        ))
        for owners in catalog.ids.values():
            if len(owners) > 1:
                diagnostics.extend(Diagnostic("duplicate_id", Severity.ERROR, path,
                                              "ID is claimed by multiple documents", "id") for path in owners)
        diagnostics.extend(_path_collisions(inventory.entries))

        bodies = {path: parse_body(note) for path, note in notes.items() if note.body is not None}
        resolver = LinkResolver(set(inventory.entries), bodies, self.prefix)
        links: list[LinkEdge] = []
        for path, note in notes.items():
            body_mentions = bodies[path].mentions if path in bodies else ()
            for mention in (*metadata_mentions(note), *body_mentions):
                link = resolver.resolve(path, mention)
                if link is not None:
                    link, issues = assess_link(catalog, link, mention, self.prefix)
                    links.append(link)
                    diagnostics.extend(issues)

        ordered = tuple(sorted(set(diagnostics), key=lambda item: (
            item.path, item.line or 0, item.field or "", item.code, item.message,
        )))
        return AuditReport(catalog, frozenset(inventory.entries), tuple(links), ordered, unreadable, recovery)


def assess_link(
    catalog: NoteCatalog, link: LinkEdge, mention: Mention, obsidian_prefix: tuple[str, ...],
) -> tuple[LinkEdge, list[Diagnostic]]:
    structured = link.role in _STRUCTURED_ROLES

    def issue(code: str, level: Severity, message: str) -> Diagnostic:
        return Diagnostic(code, level, link.source, message, mention.field, link.line)

    issues = []
    if link.state != LinkState.RESOLVED:
        level = Severity.ERROR if structured and link.state != LinkState.UNVERIFIED_FRAGMENT else Severity.WARNING
        issues.append(issue(link.state.value, level, _LINK_MESSAGES[link.state]))
    if not structured:
        return link, issues

    source = catalog._link_endpoint(link.source)
    if source is None or source[0] not in _STRUCTURED_SOURCE_STATES:
        issues.append(issue("invalid_note_source", Severity.ERROR, "Structured link requires a valid source note"))
        return replace(link, validity=LinkValidity.REJECTED, validation_code="invalid_note_source"), issues

    if link.target is None:
        return link, issues
    target = catalog._link_endpoint(link.target)
    if target is None or target[0] in _UNTRUSTED_SCHEMA_STATES:
        issues.append(issue("invalid_note_target", Severity.ERROR, "Structured link requires a readable note target"))
        return replace(link, validity=LinkValidity.REJECTED, validation_code="invalid_note_target"), issues

    expected = _EXPECTED_TYPES.get(link.role)
    if expected:
        target_state, target_type = target
        if target_state is NoteState.LEGACY:
            issues.append(issue("legacy_target", Severity.WARNING, "Legacy target type could not be verified"))
            if link.state is LinkState.RESOLVED:
                link = replace(link, validity=LinkValidity.LEGACY_UNVERIFIED, validation_code="legacy_target")
        elif target_type != expected:
            issues.append(issue("wrong_target_type", Severity.ERROR, f"Linked note must have type {expected}"))
            link = replace(link, validity=LinkValidity.REJECTED, validation_code="wrong_target_type")

    name = PurePosixPath(link.target)
    canonical = "/".join((*obsidian_prefix, *name.parts[:-1], name.stem))
    if mention.destination.partition("#")[0] != canonical:
        issues.append(issue("noncanonical_wikilink", Severity.WARNING,
                            "Use the Obsidian-root path without the .md suffix"))
    return link, issues


def _path_collisions(paths) -> list[Diagnostic]:
    groups: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            candidate = "/".join(parts[:depth])
            groups[folded(candidate)].add(candidate)
    return [
        Diagnostic("path_collision", Severity.WARNING, path, "Paths collide under Unicode normalization or case folding")
        for variants in groups.values() if len(variants) > 1 for path in sorted(variants)
    ]
