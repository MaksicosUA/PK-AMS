from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Literal

from .audit import AuditReport
from .links import LinkRole, LinkState, LinkValidity
from .query_types import (
    MAX_LIMIT, DiagnosticWindow, NoteSelector, NoteView, Page, archived, clipped, path_order, project_path,
)
from .repository import ReadFailure


_MAX_DEPTH = 8
_MAX_EDGES = 500
_MAX_CONTEXT = 50_000
_PER_DOCUMENT = 1200
_MAX_CANDIDATES = 20
TargetKind = Literal["note", "archived_note", "reference_file", "unreadable_note", "unresolved"]
ContextRole = Literal["project", "member", "linked"]


@dataclass(frozen=True, slots=True)
class EdgeWindow:
    limit: int = 200
    offset: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= _MAX_EDGES or self.offset < 0:
            raise ReadFailure("invalid_edge_pagination", "Edge limit must be 1–500 and offset cannot be negative")


@dataclass(frozen=True, slots=True)
class GraphNode(NoteView):
    distance: int | None


@dataclass(frozen=True, slots=True)
class GraphEdge:
    source: str
    target: str | None
    role: LinkRole
    state: LinkState
    target_kind: TargetKind
    raw: str
    fragment: str | None
    line: int | None
    candidates: tuple[str, ...]
    candidate_total: int
    source_selected: bool
    target_selected: bool
    validity: LinkValidity
    validation_code: str | None


@dataclass(frozen=True, slots=True)
class EdgePage:
    items: tuple[GraphEdge, ...]
    total: int
    unresolved_total: int
    offset: int
    next_offset: int | None
    rejected_total: int
    legacy_unverified_total: int


@dataclass(frozen=True, slots=True)
class GraphResult:
    root: str | None
    nodes: tuple[GraphNode, ...]
    edges: EdgePage
    depth: int | None
    node_limit_reached: bool
    diagnostics: DiagnosticWindow


@dataclass(frozen=True, slots=True)
class ContextDocument:
    node: GraphNode
    role: ContextRole
    excerpt: str


@dataclass(frozen=True, slots=True)
class ProjectContext:
    root: str
    documents: tuple[ContextDocument, ...]
    edges: EdgePage
    depth: int
    chars_used: int
    context_truncated: bool
    node_limit_reached: bool
    diagnostics: DiagnosticWindow


@dataclass(frozen=True, slots=True)
class OrphanPage:
    results: tuple[GraphNode, ...]
    total: int
    offset: int
    next_offset: int | None
    edges: EdgePage
    diagnostics: DiagnosticWindow


class KnowledgeGraph:
    """Query views over the existing audited links. No inferred edges are added."""

    def __init__(self, report: AuditReport):
        self._catalog = report.catalog
        self._links = report.links
        self._unreadable = report.unreadable_paths
        self._diagnostics = DiagnosticWindow.from_report(report)
        self._active = frozenset(path for path, note in report.catalog.notes.items() if not archived(note))
        self._all = frozenset(report.catalog.notes)
        incoming = report.backlink_index()
        self._project_members = {
            path: frozenset(edge.source for edge in edges if edge.role is LinkRole.PROJECTS and edge.source != path)
            for path, edges in incoming.items() if path in self._all
        }
        neighbors: dict[str, set[str]] = defaultdict(set)
        for target, edges in incoming.items():
            if target in self._all:
                for link in edges:
                    if link.source in self._all and link.source != target:
                        neighbors[link.source].add(target)
                        neighbors[target].add(link.source)
        self._neighbors = {path: tuple(sorted(paths, key=path_order)) for path, paths in neighbors.items()}
        self._incident: dict[str, list[int]] = defaultdict(list)
        for index, link in enumerate(report.links):
            self._incident[link.source].append(index)
            if link.target is not None and link.target != link.source:
                self._incident[link.target].append(index)

    def get_related_notes(
        self, selector: NoteSelector, *, depth: int = 1, limit: int = 50,
        include_archived: bool = False, edge_window: EdgeWindow = EdgeWindow(),
    ) -> GraphResult:
        return self.get_knowledge_graph(
            selector, depth=depth, limit=limit, include_archived=include_archived, edge_window=edge_window,
        )

    def get_knowledge_graph(
        self, selector: NoteSelector | None = None, *, depth: int | None = None, limit: int = 50,
        include_archived: bool = False, edge_window: EdgeWindow = EdgeWindow(),
    ) -> GraphResult:
        _validate_limits(limit, depth)
        visible = self._visible(include_archived)
        if selector is None:
            if depth is not None:
                raise ReadFailure("invalid_depth", "Specify a graph root when using a depth")
            nodes, limited = dict.fromkeys(sorted(visible, key=path_order)[:limit]), len(visible) > limit
            root = None
        else:
            root = self._root(selector, visible)
            depth = 2 if depth is None else depth
            nodes, limited = self._walk(root, visible, depth, limit)
        return GraphResult(root, self._nodes(nodes), self._edge_page(nodes, visible, edge_window), depth,
                           limited, self._diagnostics)

    def get_project_context(
        self, selector: NoteSelector, *, depth: int = 1, limit: int = 50, max_chars: int = 8000,
        include_archived: bool = False, edge_window: EdgeWindow = EdgeWindow(),
    ) -> ProjectContext:
        _validate_limits(limit, depth)
        if not 0 <= max_chars <= _MAX_CONTEXT:
            raise ReadFailure("invalid_context_limit", "Context character budget must be 0–50000")
        visible = self._visible(include_archived)
        root = self._root(selector, visible)
        project_path(self._catalog.notes[root])
        members = self._project_members.get(root, frozenset())
        nodes, limited = self._walk(root, visible, depth, limit, priority=members)
        remaining = max_chars
        documents = []
        truncated = False
        for node in self._nodes(nodes):
            body = self._catalog.notes[node.path].body or ""
            excerpt = clipped(body, min(_PER_DOCUMENT, remaining))
            remaining -= len(excerpt)
            truncated = truncated or len(body) > len(excerpt)
            role: ContextRole = "project" if node.path == root else ("member" if node.path in members else "linked")
            documents.append(ContextDocument(node, role, excerpt))
        return ProjectContext(root, tuple(documents), self._edge_page(nodes, visible, edge_window), depth,
                              max_chars - remaining, truncated, limited, self._diagnostics)

    def find_orphan_notes(
        self, *, page: Page = Page(), include_archived: bool = False, edge_window: EdgeWindow = EdgeWindow(),
    ) -> OrphanPage:
        visible = self._visible(include_archived)
        orphans = sorted(
            (path for path in visible if not any(peer in visible for peer in self._neighbors.get(path, ()))),
            key=path_order,
        )
        found = dict.fromkeys(orphans[page.offset:page.offset + page.limit])
        return OrphanPage(self._nodes(found), len(orphans), page.offset, page.next_offset(len(orphans)),
                          self._edge_page(found, visible, edge_window), self._diagnostics)

    def _visible(self, include_archived: bool) -> frozenset[str]:
        return self._all if include_archived else self._active

    def _root(self, selector: NoteSelector, visible: frozenset[str]) -> str:
        note = selector.resolve(self._catalog)
        if note.path not in visible:
            raise ReadFailure("archive_excluded", "Include archived documents to use this starting note")
        return note.path

    def _walk(
        self, root: str, visible: frozenset[str], depth: int, limit: int, *, priority: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, int], bool]:
        visited = {root: 0}
        queue = deque([root])
        limited = False
        while queue:
            path = queue.popleft()
            distance = visited[path]
            if distance == depth:
                continue
            neighbors = self._neighbors.get(path, ())
            if priority and path == root:
                neighbors = sorted(neighbors, key=lambda neighbor: (neighbor not in priority, path_order(neighbor)))
            for candidate in neighbors:
                if candidate in visited or candidate not in visible:
                    continue
                if len(visited) == limit:
                    limited = True
                    continue
                visited[candidate] = distance + 1
                queue.append(candidate)
        return visited, limited

    def _nodes(self, paths: dict[str, int | None]) -> tuple[GraphNode, ...]:
        nodes = []
        for path, distance in paths.items():
            note = NoteView.from_note(self._catalog.notes[path])
            nodes.append(GraphNode(note.path, note.revision, note.id, note.title, note.type, note.status, note.state, distance))
        return tuple(nodes)

    def _edge_page(self, nodes: dict[str, int | None], visible: frozenset[str], window: EdgeWindow) -> EdgePage:
        indexes = {index for path in nodes for index in self._incident.get(path, ())}
        included = [index for index in indexes if self._links[index].source in visible]
        included.sort(key=lambda index: (self._links[index].traversable, index))
        total, end = len(included), window.offset + window.limit
        result = []
        for index in included[window.offset:end]:
            link = self._links[index]
            result.append(GraphEdge(
                link.source, link.target, link.role, link.state, self._target_kind(link.target, visible),
                clipped(link.raw, 512), clipped(link.fragment, 128) if link.fragment else None, link.line,
                link.candidates[:_MAX_CANDIDATES], len(link.candidates), link.source in nodes, link.target in nodes,
                link.validity, link.validation_code,
            ))
        unresolved = sum(not self._links[index].traversable for index in included)
        rejected = sum(self._links[index].validity is LinkValidity.REJECTED for index in included)
        unverified = sum(self._links[index].validity is LinkValidity.LEGACY_UNVERIFIED for index in included)
        return EdgePage(tuple(result), total, unresolved, window.offset, end if end < total else None,
                        rejected, unverified)

    def _target_kind(self, path: str | None, visible: frozenset[str]) -> TargetKind:
        if path is None:
            return "unresolved"
        if path in visible:
            return "note"
        if path in self._all:
            return "archived_note"
        if path in self._unreadable:
            return "unreadable_note"
        return "reference_file"


def _validate_limits(limit: int, depth: int | None) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise ReadFailure("invalid_node_limit", "Node limit must be 1–100")
    if depth is not None and not 0 <= depth <= _MAX_DEPTH:
        raise ReadFailure("invalid_depth", "Graph depth must be 0–8")
