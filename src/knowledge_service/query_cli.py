import argparse
from datetime import date

from .audit import AuditReport
from .knowledge_graph import EdgeWindow, GraphResult, KnowledgeGraph, OrphanPage, ProjectContext
from .query_types import NoteSelector, Page
from .search import SearchFilters, SearchIndex, SearchPage


QUERY_COMMANDS = frozenset({"search", "project-context", "related", "graph", "orphans"})
QueryResult = SearchPage | GraphResult | ProjectContext | OrphanPage


def add_query_commands(commands: argparse._SubParsersAction) -> None:
    search = commands.add_parser("search", help="Search note titles, Markdown bodies and tags")
    search.add_argument("query", nargs="?", help="Words to find, or omit for filter-only results")
    search.add_argument("--type", dest="note_type", help="Exact YAML document type")
    search.add_argument("--status", help="Exact YAML status")
    search.add_argument("--tag", action="append", default=[], help="Require a tag (repeat to require all)")
    search.add_argument("--project", action="append", default=[], help="Require a resolved project path or ID")
    for option in ("created-from", "created-to", "updated-from", "updated-to"):
        search.add_argument(f"--{option}", type=_date, metavar="YYYY-MM-DD")
    _page_args(search)

    context = commands.add_parser("project-context", help="Collect bounded note excerpts around a project")
    context.add_argument("--max-chars", type=int, default=8000, help="Combined character budget for document excerpts")
    related = commands.add_parser("related", help="Walk confirmed links in both directions from a note")
    graph = commands.add_parser("graph", help="View the confirmed and unresolved link graph")
    for command in (context, related, graph):
        selection = command.add_mutually_exclusive_group(required=command is not graph)
        selection.add_argument("--path", help="Path relative to the Knowledge Vault")
        selection.add_argument("--id", help="Registered note ID")
        command.add_argument("--depth", type=int, default=None if command is graph else 1, help="Traversal depth, 0–8")
        command.add_argument("--limit", type=int, default=50, help="Maximum number of notes including the root")
    orphans = commands.add_parser("orphans", help="List notes without confirmed links to other visible notes")
    _page_args(orphans)
    for command in (search, context, related, graph, orphans):
        command.add_argument("--include-archived", action="store_true", help="Include archived notes in the query scope")
    for command in (context, related, graph, orphans):
        command.add_argument("--edge-limit", type=int, default=200, help="Maximum number of incident edges")
        command.add_argument("--edge-offset", type=int, default=0, help="Skip this many incident edges")


def _page_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=20, help="Maximum number of results")
    parser.add_argument("--offset", type=int, default=0, help="Skip this many matching results")


def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError("Expected a calendar date in YYYY-MM-DD form") from None


def run_query(args: argparse.Namespace, report: AuditReport) -> QueryResult:
    if args.command == "search":
        filters = SearchFilters(
            args.note_type, args.status, tuple(args.tag), tuple(args.project),
            args.created_from, args.created_to, args.updated_from, args.updated_to, args.include_archived,
        )
        return SearchIndex(report).search(args.query, filters=filters, page=Page(args.limit, args.offset))
    graph = KnowledgeGraph(report)
    edges = EdgeWindow(args.edge_limit, args.edge_offset)
    if args.command == "orphans":
        return graph.find_orphan_notes(page=Page(args.limit, args.offset), include_archived=args.include_archived,
                                       edge_window=edges)
    selector = NoteSelector(path=args.path, id=args.id) if args.path is not None or args.id is not None else None
    if args.command == "graph":
        return graph.get_knowledge_graph(selector, depth=args.depth, limit=args.limit,
                                         include_archived=args.include_archived, edge_window=edges)
    if selector is None:
        raise ValueError("Expected the note selector required by argparse")
    if args.command == "related":
        return graph.get_related_notes(selector, depth=args.depth, limit=args.limit,
                                       include_archived=args.include_archived, edge_window=edges)
    return graph.get_project_context(selector, depth=args.depth, limit=args.limit, max_chars=args.max_chars,
                                      include_archived=args.include_archived, edge_window=edges)


def query_lines(result: QueryResult):
    if isinstance(result, SearchPage):
        yield f"Results {len(result.results)} of {result.total}"
        for hit in result.results:
            yield f"{hit.score}\t{hit.path}\t{hit.snippet}"
    elif isinstance(result, ProjectContext):
        yield f"Context excerpt characters {result.chars_used}" + (" (truncated)" if result.context_truncated else "")
        for item in result.documents:
            yield f"{item.role}\t{item.node.path}\t{item.excerpt}"
    else:
        nodes = result.nodes if isinstance(result, GraphResult) else result.results
        total = len(nodes) if isinstance(result, GraphResult) else result.total
        yield f"Notes {len(nodes)} of {total}"
        for node in nodes:
            yield f"{node.state.value}\t{node.path}"
    if isinstance(result, (SearchPage, OrphanPage)) and result.next_offset is not None:
        yield f"Next result offset {result.next_offset}"
    if isinstance(result, (GraphResult, ProjectContext)) and result.node_limit_reached:
        yield "Node limit reached"
    if not isinstance(result, SearchPage):
        yield f"Edges {len(result.edges.items)} of {result.edges.total}, unresolved {result.edges.unresolved_total}"
        for edge in result.edges.items:
            label = edge.validation_code or edge.state.value
            yield f"{label}\t{edge.role.value}\t{edge.source}\t{edge.target or edge.raw}"
        if result.edges.next_offset is not None:
            yield f"Next edge offset {result.edges.next_offset}"
