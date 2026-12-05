from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath
from typing import Iterator, Literal
from unicodedata import category

from .audit import AuditReport
from .domain import NoteSnapshot, NoteState, STATUSES, tag
from .links import LinkRole, folded
from .query_types import DiagnosticWindow, NoteView, Page, active_metadata, archived, clipped, path_order, resolve_project
from .repository import ReadFailure


_MAX_QUERY_CHARS = 4096
_MAX_TERMS = 64
_SNIPPET = 180
_APOSTROPHES = frozenset("'’‘ʼ＇")
_APOSTROPHE_MAP = str.maketrans({character: "'" for character in _APOSTROPHES})
_STATUSES = frozenset(status for statuses in STATUSES.values() for status in statuses) | {"archived"}
SnippetField = Literal["title", "body", "tags", "path"]


def normalize_word(value: str) -> str:
    return folded(value.translate(_APOSTROPHE_MAP))


def _tokens(text: str) -> Iterator[tuple[str, int, int]]:
    """Yield Unicode words with original offsets for source-faithful excerpts."""
    index = 0
    length = len(text)
    while index < length:
        if not text[index].isalnum() or text[index] in _APOSTROPHES:
            index += 1
            continue
        start = index
        index += 1
        while index < length:
            character = text[index]
            if character in _APOSTROPHES:
                if index + 1 >= length or not text[index + 1].isalnum() or text[index + 1] in _APOSTROPHES:
                    break
            elif not character.isalnum() and category(character)[0] != "M":
                break
            index += 1
        yield normalize_word(text[start:index]), start, index


def _words(text: str) -> Iterator[str]:
    return (word for word, _, _ in _tokens(text))


def _matched_snippet(text: str, terms: frozenset[str]) -> str:
    for word, start, end in _tokens(text):
        if word in terms:
            left = max(0, start - min(55, max(0, _SNIPPET - 2 - (end - start))))
            right = min(len(text), left + _SNIPPET - 2)
            context = " ".join(text[left:right].split())
            return ("…" if left else "") + context + ("…" if right < len(text) else "")
    return ""


@dataclass(frozen=True, slots=True)
class SearchFilters:
    note_type: str | None = None
    status: str | None = None
    tags: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    created_from: date | None = None
    created_to: date | None = None
    updated_from: date | None = None
    updated_to: date | None = None
    include_archived: bool = False

    def __post_init__(self) -> None:
        if self.note_type is not None and self.note_type not in STATUSES:
            raise ReadFailure("invalid_filter", "Unknown document type")
        if self.status is not None and self.status not in _STATUSES:
            raise ReadFailure("invalid_filter", "Unknown document status")
        if len(self.tags) > _MAX_TERMS or len(self.projects) > _MAX_TERMS:
            raise ReadFailure("invalid_filter", "At most 64 tags and 64 projects can be filtered at once")
        try:
            for value in self.tags:
                tag(value.removeprefix("#"))
        except ValueError as error:
            raise ReadFailure("invalid_filter", str(error)) from None
        if any(not ref.strip() for ref in self.projects):
            raise ReadFailure("invalid_filter", "Project selectors must be nonempty")
        for after, before in ((self.created_from, self.created_to), (self.updated_from, self.updated_to)):
            if after is not None and before is not None and after > before:
                raise ReadFailure("invalid_filter", "Date range begins after it ends")


@dataclass(frozen=True, slots=True)
class SearchResult(NoteView):
    score: int
    snippet: str
    snippet_field: SnippetField


@dataclass(frozen=True, slots=True)
class SearchPage:
    results: tuple[SearchResult, ...]
    total: int
    offset: int
    next_offset: int | None
    diagnostics: DiagnosticWindow


@dataclass(slots=True)
class _Document:
    note: NoteSnapshot
    title: str
    title_words: tuple[str, ...]
    title_terms: frozenset[str]
    tags: tuple[str, ...]
    tag_terms: frozenset[str]
    tag_names: frozenset[str]
    body_terms: Counter[str]
    path_terms: frozenset[str]
    projects: frozenset[str]

    @classmethod
    def build(cls, note: NoteSnapshot, projects: set[str]) -> "_Document":
        metadata = active_metadata(note)
        title = metadata.title if metadata else PurePosixPath(note.path).stem
        title_words = tuple(_words(title))
        tags = tuple(metadata.tags) if metadata else ()
        return cls(
            note, title, title_words, frozenset(title_words), tags,
            frozenset(word for tag in tags for word in _words(tag)),
            frozenset(normalize_word(tag) for tag in tags),
            Counter(_words(note.body or "")),
            frozenset(_words(note.path)) if note.state is NoteState.LEGACY else frozenset(),
            frozenset(projects),
        )

    def accepts(self, filters: SearchFilters, tags: frozenset[str], projects: frozenset[str]) -> bool:
        if not filters.include_archived and archived(self.note):
            return False
        if not tags <= self.tag_names or not projects <= self.projects:
            return False
        metadata = active_metadata(self.note)
        if filters.note_type is not None and (metadata is None or metadata.type != filters.note_type):
            return False
        if filters.status is not None and (metadata is None or metadata.status != filters.status):
            return False
        if metadata is None:
            return all(bound is None for bound in (
                filters.created_from, filters.created_to, filters.updated_from, filters.updated_to,
            ))
        return (
            _in_range(metadata.created, filters.created_from, filters.created_to)
            and _in_range(metadata.updated, filters.updated_from, filters.updated_to)
        )

    def term_score(self, term: str) -> int:
        return (8 * (term in self.title_terms) + 5 * (term in self.tag_terms)
                + 2 * min(self.body_terms[term], 3) + 2 * (term in self.path_terms))

    def result(self, score: int, terms: frozenset[str]) -> SearchResult:
        view = NoteView.from_note(self.note)
        snippet, field = self._snippet(terms)
        return SearchResult(view.path, view.revision, view.id, view.title, view.type, view.status, view.state,
                            score, snippet, field)

    def _snippet(self, terms: frozenset[str]) -> tuple[str, SnippetField]:
        body = self.note.body or ""
        if terms and any(term in self.body_terms for term in terms):
            return _matched_snippet(body, terms), "body"
        if terms & self.title_terms:
            return _matched_snippet(self.title, terms), "title"
        if terms & self.tag_terms:
            matching_tags = " ".join("#" + value for value in self.tags if terms.intersection(_words(value)))
            return _matched_snippet(matching_tags, terms), "tags"
        if terms & self.path_terms:
            return _matched_snippet(self.note.path, terms), "path"
        preview = clipped(" ".join(body[:2 * _SNIPPET].split()), _SNIPPET)
        return (preview, "body") if preview else (clipped(self.title, _SNIPPET), "title")


def _in_range(value: date, start: date | None, end: date | None) -> bool:
    return (start is None or start <= value) and (end is None or value <= end)


class SearchIndex:
    """An in-memory projection of the existing read-only catalog and resolved links."""

    def __init__(self, report: AuditReport):
        self._catalog = report.catalog
        self._diagnostics = DiagnosticWindow.from_report(report)
        membership: dict[str, set[str]] = defaultdict(set)
        for link in report.links:
            if link.role is LinkRole.PROJECTS and link.traversable and link.target is not None:
                membership[link.source].add(link.target)
        self._documents = {path: _Document.build(note, membership.get(path, set()))
                           for path, note in self._catalog.notes.items()}
        self._postings: dict[str, set[str]] = defaultdict(set)
        for path, doc in self._documents.items():
            for word in doc.title_terms | doc.tag_terms | doc.body_terms.keys() | doc.path_terms:
                self._postings[word].add(path)

    def search(self, query: str | None = None, *, filters: SearchFilters = SearchFilters(),
               page: Page = Page()) -> SearchPage:
        text = query or ""
        if len(text) > _MAX_QUERY_CHARS:
            raise ReadFailure("invalid_query", "Search query exceeds 4096 characters")
        words = tuple(_words(text))
        if (text.strip() and not words) or len(words) > _MAX_TERMS:
            raise ReadFailure("invalid_query", "Search requires Unicode words and accepts at most 64 terms")
        unique = frozenset(words)
        tags = frozenset(normalize_word(tag.removeprefix("#")) for tag in filters.tags)
        projects = frozenset(resolve_project(self._catalog, reference) for reference in filters.projects)
        ranked = []
        for path in self._matching(unique):
            document = self._documents[path]
            if document.accepts(filters, tags, projects):
                score = sum(document.term_score(term) for term in unique)
                if words and words == document.title_words:
                    score += 10
                ranked.append((score, path))
        ranked.sort(key=lambda item: (-item[0], path_order(item[1])))
        results = tuple(self._documents[path].result(score, unique)
                        for score, path in ranked[page.offset:page.offset + page.limit])
        return SearchPage(results, len(ranked), page.offset, page.next_offset(len(ranked)), self._diagnostics)

    def _matching(self, terms: frozenset[str]):
        if not terms:
            return self._documents.keys()
        postings = sorted((self._postings.get(term, set()) for term in sorted(terms)), key=len)
        return postings[0].intersection(*postings[1:])
