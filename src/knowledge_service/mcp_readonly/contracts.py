from dataclasses import dataclass
from itertools import islice
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ..domain import CONTROLS, STATUSES, NoteState, NoteType, tag
from ..links import LinkRole
from ..repository import ReadFailure, path_parts
from ..search import _MAX_QUERY_CHARS, _MAX_TERMS, _words


FRAME_BYTES = 32_768
WIRE_RESULT_BYTES = 65_536
PAYLOAD_BYTES = 23_000
MAX_CONTEXT = 4_000
MAX_DEPTH = 3
MAX_RESULTS = 25
MAX_EDGES = 75
MAX_SAMPLES = 200

# Keep schema-only expressions in the ECMAScript subset used by JSON Schema.
_END = r"(?![\s\S])"
_CONTROLS = CONTROLS.pattern[1:-1]
_PATH_EXTRA = "%:#?"
_PATH_FORBIDDEN = rf"/\\{_PATH_EXTRA}{_CONTROLS}"
_SEGMENT = rf"[^.{_PATH_FORBIDDEN}][^{_PATH_FORBIDDEN}]*"
_WHITESPACE = r"\x20\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000"
_TAG_FORBIDDEN = _CONTROLS + _WHITESPACE
_SEARCH_STATUSES = tuple(sorted({"archived", *(status for values in STATUSES.values() for status in values)}))


def validate_note_path(value: str) -> str:
    try:
        path_parts(value)
    except ReadFailure:
        raise ValueError("Expected a visible relative POSIX path") from None
    if any(char in value for char in _PATH_EXTRA):
        raise ValueError("Expected a visible relative POSIX path")
    return value


def _status(value: str) -> str:
    if value not in _SEARCH_STATUSES:
        raise ValueError("Unknown document status")
    return value


def _search_tag(value: str) -> str:
    tag(value.removeprefix("#"))
    return value


def _query(value: str) -> str:
    terms = sum(1 for _ in islice(_words(value), _MAX_TERMS + 1))
    if (value.strip() and not terms) or terms > _MAX_TERMS:
        raise ValueError("Expected a blank query or at most 64 Unicode words")
    return value


PathText = Annotated[str, Field(
    min_length=1, max_length=240, json_schema_extra={"pattern": rf"^(?:{_SEGMENT}/)*{_SEGMENT}{_END}"},
), AfterValidator(validate_note_path)]
StatusText = Annotated[str, Field(json_schema_extra={"enum": list(_SEARCH_STATUSES)}), AfterValidator(_status)]
TagText = Annotated[str, Field(
    min_length=1, max_length=64,
    json_schema_extra={"pattern": rf"^(?!#?[0-9]+{_END})#?[^#{_TAG_FORBIDDEN}][^{_TAG_FORBIDDEN}]*{_END}"},
), AfterValidator(_search_tag)]
QueryText = Annotated[str, Field(
    max_length=_MAX_QUERY_CHARS, description="Blank for all results, otherwise up to 64 Unicode search terms.",
    json_schema_extra={"not": {"allOf": [
        {"pattern": rf"^[\x00-\x7f]*{_END}"},
        {"pattern": r"[^\x09-\x0d\x1c-\x20]"},
        {"not": {"pattern": r"[A-Za-z0-9]"}},
    ]}},
), AfterValidator(_query)]
NoteId = Annotated[str, Field(
    min_length=36, max_length=36,
    pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
)]
Offset = Annotated[int, Field(ge=0, le=500)]
Limit = Annotated[int, Field(ge=1, le=MAX_RESULTS)]
Depth = Annotated[int, Field(ge=0, le=MAX_DEPTH)]
ContextSize = Annotated[int, Field(ge=0, le=MAX_CONTEXT)]
ToolName = Literal["get_note", "list_notes", "search_notes", "get_project_context",
                   "get_related_notes", "get_backlinks", "get_knowledge_graph"]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class LaunchPolicy(StrictModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    principal: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
    notes: tuple[PathText, ...] = Field(default=(), max_length=MAX_RESULTS)
    projects: tuple[Literal["alpha", "beta"], ...] = Field(default=(), max_length=2)
    samples: int = Field(default=0, ge=0, le=MAX_SAMPLES)
    allow_archived: bool = False


class Selection(StrictModel):
    model_config = ConfigDict(json_schema_extra={
        "oneOf": [
            {"required": ["path"], "properties": {"path": {"type": "string"}, "id": {"type": "null"}}},
            {"required": ["id"], "properties": {"id": {"type": "string"}, "path": {"type": "null"}}},
        ],
    })

    path: PathText | None = None
    id: NoteId | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if (self.id is None) == (self.path is None):
            raise ValueError("A note selector needs exactly one field")
        return self


class GetArgs(Selection):
    max_chars: ContextSize = 3_000
    include_archived: bool = False


class ListArgs(StrictModel):
    limit: Limit = 20
    offset: Offset = 0
    include_archived: bool = False


class SearchArgs(ListArgs):
    query: QueryText = ""
    type: NoteType | None = None
    status: StatusText | None = None
    tags: list[TagText] = Field(default_factory=list, max_length=16)
    project: Selection | None = None


class BacklinksArgs(Selection):
    limit: Limit = 20
    offset: Offset = 0
    include_archived: bool = False


class GraphArgs(StrictModel):
    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["depth"], "properties": {"depth": {"type": "integer"}}},
        "then": {"required": ["note"], "properties": {"note": {"type": "object"}}},
    })

    note: Selection | None = None
    depth: Depth | None = None
    limit: Limit = 15
    edge_limit: int = Field(default=30, ge=1, le=MAX_EDGES)
    edge_offset: Offset = 0
    include_archived: bool = False

    @model_validator(mode="after")
    def depth_needs_root(self) -> Self:
        if self.depth is not None and self.note is None:
            raise ValueError("Depth requires a root")
        return self


class RelatedArgs(GraphArgs):
    note: Selection


class ContextArgs(RelatedArgs):
    max_chars: ContextSize = 3_000


class NoteInfo(BaseModel):
    path: str
    id: str | None
    revision: str
    title: str
    type: NoteType | None
    status: str | None
    state: NoteState


class Node(NoteInfo):
    distance: int | None


class SearchHit(NoteInfo):
    score: int
    snippet: str


class Edge(BaseModel):
    source: str
    target: str
    role: LinkRole


class UntrustedResult(BaseModel):
    untrusted_content: Literal[True] = True


class NoteResult(UntrustedResult):
    note: NoteInfo
    text: str
    truncated: bool


class NoteList(UntrustedResult):
    items: list[NoteInfo]
    total: int
    next_offset: int | None


class SearchResult(UntrustedResult):
    items: list[SearchHit]
    total: int
    next_offset: int | None


class BacklinkResult(UntrustedResult):
    target: str
    items: list[Edge]
    total: int
    next_offset: int | None


class GraphResult(UntrustedResult):
    root: str | None
    nodes: list[Node]
    edges: list[Edge]
    edge_total: int
    next_edge_offset: int | None
    node_limit_reached: bool


class ContextDocument(BaseModel):
    note: Node
    role: Literal["project", "member", "linked"]
    excerpt: str


class ContextResult(UntrustedResult):
    root: str
    documents: list[ContextDocument]
    edges: list[Edge]
    edge_total: int
    next_edge_offset: int | None
    truncated: bool
    node_limit_reached: bool


@dataclass(frozen=True, slots=True)
class ToolSpec:
    input: type[StrictModel]
    output: type[UntrustedResult]
    description: str


TOOLS: dict[str, ToolSpec] = {
    "get_note": ToolSpec(GetArgs, NoteResult, "Read bounded text from one visible synthetic note."),
    "list_notes": ToolSpec(ListArgs, NoteList, "List visible synthetic notes with pagination."),
    "search_notes": ToolSpec(SearchArgs, SearchResult, "Search visible synthetic note text and metadata."),
    "get_project_context": ToolSpec(ContextArgs, ContextResult, "Collect bounded context from a visible synthetic project."),
    "get_related_notes": ToolSpec(RelatedArgs, GraphResult, "Traverse visible links from a synthetic note."),
    "get_backlinks": ToolSpec(BacklinksArgs, BacklinkResult, "List visible incoming links to one synthetic note."),
    "get_knowledge_graph": ToolSpec(GraphArgs, GraphResult, "Read the visible synthetic graph or a rooted projection."),
}


class WorkRequest(StrictModel):
    policy: LaunchPolicy
    name: ToolName
    arguments: dict


ERRORS = {
    "invalid_arguments": "Invalid tool arguments.",
    "not_found": "The requested object is unavailable.",
    "tool_unavailable": "The requested tool is unavailable.",
    "limit_exceeded": "The result exceeds the response budget. Use a smaller page or context.",
    "timeout": "The request exceeded its execution budget.",
    "busy": "A request is already running.",
    "unavailable": "The service could not complete the request.",
}


class AccessDenied(Exception):
    """The public result matches absence."""
