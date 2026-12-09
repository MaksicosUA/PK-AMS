"""Scoped read operations reuse the existing audit, catalog, search and graph."""

from dataclasses import asdict
from collections.abc import Iterator

from ..audit import AuditReport
from ..links import LinkEdge
from ..knowledge_graph import EdgeWindow, KnowledgeGraph
from ..query_types import NoteSelector, NoteView, Page, clipped, path_order
from ..repository import ReadFailure
from ..search import SearchFilters, SearchIndex
from .contracts import (
    AccessDenied, BacklinkResult, BacklinksArgs, ContextArgs, ContextDocument, ContextResult, Edge,
    GetArgs, GraphArgs, GraphResult, LaunchPolicy, ListArgs, Node, NoteInfo, NoteList, NoteResult,
    SearchArgs, SearchHit, SearchResult, StrictModel, Selection, UntrustedResult, validate_note_path,
)
from .fixture import SyntheticVault, permitted, fixture_identities


def authorize(policy: LaunchPolicy, args: StrictModel) -> None:
    if isinstance(args, Selection):
        selection = args
    elif isinstance(args, SearchArgs):
        selection = args.project
    elif isinstance(args, GraphArgs):
        selection = args.note
    else:
        return
    if selection is None:
        return
    paths = permitted(policy, include_archived=args.include_archived)
    if selection.path is not None:
        try:
            validate_note_path(selection.path)
        except ValueError:
            raise ReadFailure("unsafe_path", "Expected a relative note path") from None
        if selection.path not in paths:
            raise AccessDenied
    elif selection.id not in fixture_identities(policy.samples, paths).values():
        raise AccessDenied


def _select(report: AuditReport, args: Selection) -> str:
    try:
        return NoteSelector(path=args.path, id=args.id).resolve(report.catalog).path
    except ReadFailure as error:
        if error.code in {"not_found", "duplicate_id", "id_inventory_unknown", "invalid_id_owner"}:
            raise AccessDenied from None
        raise


def _note(view: NoteView) -> NoteInfo:
    return NoteInfo(path=view.path, id=view.id, revision=view.revision, title=view.title,
                    type=view.type, status=view.status, state=view.state)


def _edges(items: tuple[LinkEdge, ...]) -> list[Edge]:
    return [Edge(source=item.source, target=item.target, role=item.role)
            for item in items if item.target is not None]


def _induced_edges(report: AuditReport, selected: set[str], window: EdgeWindow) -> tuple[list[Edge], int, int | None]:
    links = tuple(edge for edge in report.links if edge.source in selected and edge.target in selected)
    following = window.offset + window.limit
    return _edges(links[window.offset:following]), len(links), following if following < len(links) else None


def perform(policy: LaunchPolicy, args: StrictModel) -> UntrustedResult:
    authorize(policy, args)
    report = SyntheticVault(policy, include_archived=args.include_archived).audit()
    if isinstance(args, (GetArgs, BacklinksArgs)):
        path = _select(report, args)
        if isinstance(args, GetArgs):
            note = report.catalog.by_path(path)
            text = note.body or ""
            return NoteResult(note=_note(NoteView.from_note(note)), text=clipped(text, args.max_chars),
                              truncated=len(text) > args.max_chars)
        links = report.backlinks(path)
        page = Page(args.limit, args.offset)
        return BacklinkResult(target=path, items=_edges(links[page.offset:page.offset + page.limit]),
                              total=len(links), next_offset=page.next_offset(len(links)))
    if isinstance(args, SearchArgs):
        projects = (_select(report, args.project),) if args.project is not None else ()
        filters = SearchFilters(note_type=args.type, status=args.status, tags=tuple(args.tags),
                                projects=projects, include_archived=args.include_archived)
        result = SearchIndex(report).search(args.query, filters=filters, page=Page(args.limit, args.offset))
        hits = [SearchHit(**_note(hit).model_dump(), score=hit.score, snippet=hit.snippet)
                for hit in result.results]
        return SearchResult(items=hits, total=result.total, next_offset=result.next_offset)
    if isinstance(args, ListArgs):
        keys = sorted(report.catalog.notes, key=path_order)
        page = Page(args.limit, args.offset)
        notes = [_note(NoteView.from_note(report.catalog.by_path(path)))
                 for path in keys[page.offset:page.offset + page.limit]]
        return NoteList(items=notes, total=len(keys), next_offset=page.next_offset(len(keys)))
    if not isinstance(args, GraphArgs):
        raise RuntimeError("Unknown tool input")
    selector = NoteSelector(path=_select(report, args.note)) if args.note is not None else None
    graph = KnowledgeGraph(report)
    window = EdgeWindow(args.edge_limit, args.edge_offset)
    # The adapter exposes induced edges only; core traverses its normal scoped graph.
    walk_edges = EdgeWindow(1)
    if isinstance(args, ContextArgs):
        context = graph.get_project_context(
            selector, depth=1 if args.depth is None else args.depth, limit=args.limit,
            max_chars=args.max_chars, include_archived=args.include_archived, edge_window=walk_edges,
        )
        items = [ContextDocument(note=Node(**asdict(item.node)), role=item.role, excerpt=item.excerpt)
                 for item in context.documents]
        edges, total, following = _induced_edges(report, {item.note.path for item in items}, window)
        return ContextResult(root=context.root, documents=items, edges=edges,
                             edge_total=total, next_edge_offset=following,
                             truncated=context.context_truncated, node_limit_reached=context.node_limit_reached)
    if selector is None or type(args) is GraphArgs:
        result = graph.get_knowledge_graph(selector, depth=args.depth, limit=args.limit,
                                           include_archived=args.include_archived, edge_window=walk_edges)
    else:
        result = graph.get_related_notes(selector, depth=1 if args.depth is None else args.depth,
                                         limit=args.limit, include_archived=args.include_archived, edge_window=walk_edges)
    edges, total, following = _induced_edges(report, {node.path for node in result.nodes}, window)
    return GraphResult(root=result.root, nodes=[Node(**asdict(node)) for node in result.nodes],
                       edges=edges, edge_total=total, next_edge_offset=following,
                       node_limit_reached=result.node_limit_reached)


def _returned_notes(result: UntrustedResult) -> Iterator[NoteInfo]:
    if isinstance(result, NoteResult):
        yield result.note
    elif isinstance(result, (NoteList, SearchResult)):
        yield from result.items
    elif isinstance(result, GraphResult):
        yield from result.nodes
    elif isinstance(result, ContextResult):
        yield from (item.note for item in result.documents)


def _returned_paths(result: UntrustedResult) -> Iterator[str]:
    if isinstance(result, BacklinkResult):
        yield result.target
        yield from (edge.source for edge in result.items)
        yield from (edge.target for edge in result.items)
    if isinstance(result, (GraphResult, ContextResult)):
        if result.root is not None:
            yield result.root
        for edge in result.edges:
            yield edge.source
            yield edge.target


def verify_output(policy: LaunchPolicy, result: UntrustedResult, *, include_archived: bool) -> None:
    paths = permitted(policy, include_archived=include_archived)
    ids = fixture_identities(policy.samples, paths)
    if any(note.path not in paths or note.id != ids[note.path] for note in _returned_notes(result)):
        raise AccessDenied
    if any(path not in paths for path in _returned_paths(result)):
        raise AccessDenied
