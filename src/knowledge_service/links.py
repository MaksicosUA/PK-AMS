from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from html.parser import HTMLParser
from pathlib import PurePosixPath
import re
from unicodedata import normalize
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline

from .domain import NoteSnapshot, WIKILINK
from .repository import ReadFailure, path_parts


class LinkRole(StrEnum):
    PROJECTS = "projects"
    RELATED = "related"
    SUPERSEDES = "supersedes"
    BODY = "body"
    EMBED = "embed"


class LinkState(StrEnum):
    RESOLVED = "resolved"
    MISSING = "missing_link"
    AMBIGUOUS = "ambiguous_link"
    OUTSIDE_SCOPE = "link_outside_scope"
    INVALID = "invalid_link"
    MISSING_FRAGMENT = "missing_fragment"
    UNVERIFIED_FRAGMENT = "unverified_fragment"


class LinkValidity(StrEnum):
    CONFIRMED = "confirmed"
    UNRESOLVED = "unresolved"
    LEGACY_UNVERIFIED = "legacy_unverified"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Mention:
    role: LinkRole
    raw: str
    destination: str
    wiki: bool
    line: int | None = None
    field: str | None = None


@dataclass(frozen=True, slots=True)
class LinkEdge:
    source: str
    role: LinkRole
    raw: str
    state: LinkState
    target: str | None = None
    fragment: str | None = None
    line: int | None = None
    candidates: tuple[str, ...] = ()
    validity: LinkValidity = LinkValidity.CONFIRMED
    validation_code: str | None = None

    @property
    def traversable(self) -> bool:
        return self.state is LinkState.RESOLVED and self.validity is not LinkValidity.REJECTED

    def preserves_target(self, after: "LinkEdge | None", expected_target: str | None) -> bool:
        return (after is not None and self.traversable and after.traversable
                and after.target == expected_target and after.fragment == self.fragment)


@dataclass(frozen=True, slots=True)
class ParsedBody:
    mentions: tuple[Mention, ...]
    headings: frozenset[str]
    slugs: frozenset[str]
    blocks: frozenset[str]
    unchecked_lines: tuple[int, ...] = ()


def folded(value: str) -> str:
    return normalize("NFC", value).casefold()


def _wiki_rule(state: StateInline, silent: bool) -> bool:
    start = state.pos
    embed = state.src.startswith("![[", start)
    match = WIKILINK.match(state.src, start + int(embed), state.posMax)
    if match is None:
        return False
    if not silent:
        token = state.push("obsidian_link", "", 0)
        token.content = state.src[start:match.end()]
        token.meta = {"destination": match["target"], "embed": embed}
    state.pos = match.end()
    return True


_MARKDOWN = MarkdownIt("commonmark")
_MARKDOWN.inline.ruler.before("link", "obsidian_wikilink", _wiki_rule)
_BLOCK_ID = re.compile(r"(?m)(?:^|[ \t])\^([A-Za-z0-9-]+)[ \t]*$")


class _HtmlReferences(HTMLParser):
    unchecked = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in {"href", "src", "srcset", "xlink:href", "data", "poster"} and value is not None:
                try:
                    url = urlsplit(value)
                except ValueError:
                    self.unchecked = True
                else:
                    external = url.scheme in {"http", "https", "mailto"} or not url.scheme and bool(url.netloc)
                    if name == "srcset" or not external:
                        self.unchecked = True


def _unchecked_html(text: str) -> bool:
    parser = _HtmlReferences()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, AssertionError):
        return True
    return parser.unchecked


def _allocate_slug(slug: str, slugs: set[str], next_suffix: dict[str, int]) -> None:
    candidate = slug
    if candidate in slugs:
        suffix = next_suffix.get(slug, 1)
        candidate = f"{slug}-{suffix}"
        while candidate in slugs:
            suffix += 1
            candidate = f"{slug}-{suffix}"
        next_suffix[slug] = suffix + 1
    slugs.add(candidate)


def parse_body(note: NoteSnapshot) -> ParsedBody:
    mentions: list[Mention] = []
    headings: set[str] = set()
    slugs: set[str] = set()
    next_suffix: dict[str, int] = {}
    blocks: set[str] = set()
    unchecked: list[int] = []
    pending_heading = False
    for token in _MARKDOWN.parse(note.body or ""):
        if token.type == "heading_open":
            pending_heading = True
        elif token.type == "html_block" and _unchecked_html(token.content):
            unchecked.append(note.body_start_line + token.map[0] if token.map else note.body_start_line)
        elif token.type == "inline":
            children = token.children or []
            line = note.body_start_line + token.map[0] if token.map else note.body_start_line
            if pending_heading:
                title = "".join(child.content for child in children if child.type in {"text", "code_inline", "image"})
                headings.add(folded(title.strip()))
                slug = "-".join(re.sub(r"[^\w\s-]", "", folded(title)).split())
                if slug:
                    _allocate_slug(slug, slugs, next_suffix)
                pending_heading = False
            blocks.update(_BLOCK_ID.findall(token.content))
            for child in children:
                if child.type == "obsidian_link":
                    role = LinkRole.EMBED if child.meta["embed"] else LinkRole.BODY
                    mentions.append(Mention(role, child.content, child.meta["destination"], True, line))
                elif child.type == "link_open" and (link := child.attrGet("href")) is not None:
                    mentions.append(Mention(LinkRole.BODY, link, link, False, line))
                elif child.type == "image" and (link := child.attrGet("src")) is not None:
                    mentions.append(Mention(LinkRole.EMBED, link, link, False, line))
                elif child.type == "html_inline" and _unchecked_html(child.content):
                    unchecked.append(line)
    return ParsedBody(tuple(mentions), frozenset(headings), frozenset(slugs), frozenset(blocks), tuple(unchecked))


def metadata_mentions(note: NoteSnapshot) -> tuple[Mention, ...]:
    if note.metadata is None:
        return ()
    mentions = []
    for role in (LinkRole.PROJECTS, LinkRole.RELATED, LinkRole.SUPERSEDES):
        for index, raw in enumerate(getattr(note.metadata, role.value, None) or (), 1):
            match = WIKILINK.fullmatch(raw)
            if match is not None:
                mentions.append(Mention(role, raw, match["target"], True, field=f"{role.value}.{index - 1}"))
    return tuple(mentions)


def _join(base: tuple[str, ...], path: str) -> str:
    parts = list(base)
    for piece in path.split("/"):
        if piece == ".":
            continue
        if piece == "..":
            if not parts:
                raise ReadFailure("outside", "Link leaves the Knowledge Vault")
            parts.pop()
        else:
            path_parts(piece)
            parts.append(piece)
    result = "/".join(parts)
    path_parts(result)
    return result


class LinkResolver:
    def __init__(self, paths: set[str], bodies: dict[str, ParsedBody], obsidian_prefix: tuple[str, ...]):
        self.paths = paths
        self.bodies = bodies
        self.prefix = obsidian_prefix
        by_name: dict[str, list[str]] = defaultdict(list)
        for path in sorted(paths):
            filename = PurePosixPath(path).name
            by_name[folded(filename)].append(path)
            if filename.lower().endswith(".md"):
                by_name[folded(filename[:-3])].append(path)
        self.by_name = by_name

    def _exact(self, candidate: str) -> tuple[str, ...]:
        if candidate in self.paths:
            return (candidate,)
        markdown = candidate + ".md"
        return (markdown,) if markdown in self.paths and not candidate.lower().endswith(".md") else ()

    def _candidates(self, source: str, raw: str, wiki: bool) -> tuple[str, ...]:
        if not raw:
            return (source,)
        at_root = raw.startswith("/")
        path = raw.removeprefix("/")
        relative = tuple(path.split("/"))
        if self.prefix and relative[:len(self.prefix)] == self.prefix:
            return self._exact(_join((), "/".join(relative[len(self.prefix):])))
        if at_root:
            if self.prefix:
                raise ReadFailure("outside", "Obsidian-root link points outside the Knowledge Vault")
            return self._exact(_join((), path))
        parent = PurePosixPath(source).parts[:-1]
        if path.startswith(("./", "../")):
            return self._exact(_join(parent, path))
        if wiki:
            normalized = _join((), path)
            return self._exact(normalized) if len(relative) > 1 else tuple(self.by_name.get(folded(normalized), ()))
        return self._exact(_join(parent, path)) or self._exact(_join((), path))

    def resolve(self, source: str, mention: Mention) -> LinkEdge | None:
        def edge(state: LinkState, target: str | None = None, fragment: str | None = None,
                 candidates: tuple[str, ...] = ()) -> LinkEdge:
            validity = LinkValidity.CONFIRMED if state is LinkState.RESOLVED else LinkValidity.UNRESOLVED
            return LinkEdge(source, mention.role, mention.raw, state, target, fragment, mention.line, candidates, validity)

        if mention.wiki:
            path, _, fragment = mention.destination.strip().partition("#")
            path = path.strip()
        else:
            if any(char in mention.destination for char in "\r\n\t"):
                return edge(LinkState.INVALID)
            try:
                url = urlsplit(mention.destination)
                if url.scheme or url.netloc:
                    return None
                path, fragment = unquote(url.path, errors="strict"), unquote(url.fragment, errors="strict")
            except (ValueError, UnicodeError):
                return edge(LinkState.INVALID)
        if not path and fragment.startswith(("#", "^^")):
            return edge(LinkState.UNVERIFIED_FRAGMENT, fragment=fragment)
        try:
            matches = self._candidates(source, path, mention.wiki)
        except ReadFailure as error:
            return edge(LinkState.OUTSIDE_SCOPE if error.code == "outside" else LinkState.INVALID, fragment=fragment or None)
        if not matches:
            return edge(LinkState.MISSING, fragment=fragment or None)
        if len(matches) > 1:
            return edge(LinkState.AMBIGUOUS, fragment=fragment or None, candidates=matches)
        target = matches[0]
        if not fragment:
            return edge(LinkState.RESOLVED, target)
        return edge(self._fragment_state(target, fragment, mention.wiki), target, fragment)

    def _fragment_state(self, target: str, fragment: str, wiki: bool) -> LinkState:
        body = self.bodies.get(target)
        if body is None or "#" in fragment:
            return LinkState.UNVERIFIED_FRAGMENT
        if fragment.startswith("^"):
            found = fragment[1:] in body.blocks
        elif wiki:
            found = folded(fragment.strip()) in body.headings
        else:
            found = folded(fragment) in body.slugs
        return LinkState.RESOLVED if found else LinkState.MISSING_FRAGMENT
