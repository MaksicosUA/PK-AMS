from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from .audit import assess_link
from .domain import NoteSnapshot, NoteState, WIKILINK
from .links import LinkResolver, LinkRole, LinkState, Mention, metadata_mentions, parse_body
from .repository import ReadFailure
from .write_storage import WriteFailure, WriteSession
from .yaml_codec import _split

if TYPE_CHECKING:
    from .write_service import _CatalogView


def _yaml_links(value: object) -> Iterable[Mention]:
    if isinstance(value, str):
        for match in WIKILINK.finditer(value):
            yield Mention(LinkRole.BODY, match.group(), match["target"], True)
    elif isinstance(value, list):
        for item in value:
            yield from _yaml_links(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _yaml_links(item)


def _raw_header_links(session: WriteSession, path: str, view: _CatalogView) -> tuple[Mention, ...]:
    # Reference-only Markdown and legacy YAML have no domain model. Treat explicit
    # wikilinks in their headers conservatively, without interpreting arbitrary YAML.
    data, _ = session.repository._read(session.root, tuple(path.split("/")), view.inventory.entries[path])
    parts = _split(data.decode("utf-8-sig"))
    return tuple(_yaml_links(parts.header)) if parts.header else ()


def _link_sources(
    session: WriteSession, view: _CatalogView, paths: set[str], *, moving: bool,
) -> tuple[dict[str, NoteSnapshot], dict[str, tuple[Mention, ...]]]:
    originals = {path: note for path, note in view.catalog.notes.items() if path in paths}
    headers: dict[str, tuple[Mention, ...]] = {}
    for path in sorted(paths):
        if not path.lower().endswith(".md"):
            continue
        try:
            if path not in originals:
                snapshot = session.read_from_inventory(path, view.inventory.entries[path])
                if moving and snapshot.body is None:
                    raise ValueError("Reference-only Markdown is not readable")
                originals[path] = snapshot
                if snapshot.body is not None:
                    headers[path] = _raw_header_links(session, path, view)
            elif originals[path].state is NoteState.LEGACY:
                headers[path] = _raw_header_links(session, path, view)
            elif moving and originals[path].state in {NoteState.INVALID, NoteState.UNSUPPORTED_VERSION}:
                raise ValueError("The links of a note with invalid metadata cannot be certified")
        except (ReadFailure, OSError, ValueError):
            code = "move_links_unknown" if moving else "create_links_unknown"
            raise WriteFailure(code, "Cannot verify all links in this Markdown file", path=path) from None
    return originals, headers


def verify_create_links(session: WriteSession, view: _CatalogView, candidate: NoteSnapshot) -> None:
    paths = set(view.inventory.entries)
    originals, headers = _link_sources(session, view, paths, moving=False)

    prefix = session.repository.config.obsidian_prefix
    bodies = {path: parse_body(note) for path, note in originals.items() if note.body is not None}
    before = LinkResolver(paths, bodies, prefix)
    after = LinkResolver(paths | {candidate.path}, {**bodies, candidate.path: parse_body(candidate)}, prefix)
    for path, note in originals.items():
        body = bodies.get(path)
        extra = tuple(_yaml_links(note.metadata.model_extra)) if note.metadata else ()
        for mention in (*metadata_mentions(note), *extra, *headers.get(path, ()), *(body.mentions if body else ())):
            old = before.resolve(path, mention)
            if old is None or not old.traversable:
                continue
            old, _ = assess_link(view.catalog, old, mention, prefix)
            if not old.traversable:
                continue
            new = after.resolve(path, mention)
            if not old.preserves_target(new, old.target):
                raise WriteFailure("create_link_conflict", "Creating the note would change an existing link target", path=path)


def verify_move_links(session: WriteSession, view: _CatalogView, source: str, candidate: NoteSnapshot) -> None:
    target = candidate.path
    paths = set(view.inventory.entries) - {target}
    original, headers = _link_sources(session, view, paths, moving=True)

    bodies = {path: parse_body(note) for path, note in original.items()}
    prefix = session.repository.config.obsidian_prefix
    before = LinkResolver(paths, bodies, prefix)
    after_bodies = {**bodies, target: bodies[source]}
    after_bodies.pop(source)
    after = LinkResolver(paths - {source} | {target}, after_bodies, prefix)

    def moved(path: str | None) -> str | None:
        return target if path == source else path

    for path, note in original.items():
        body = bodies[path]
        if body.unchecked_lines:
            raise WriteFailure("move_links_unknown", "Unverified local HTML references require manual review", path=path)
        extra = tuple(_yaml_links(note.metadata.model_extra)) if note.metadata else ()
        for mention in (*metadata_mentions(note), *extra, *headers.get(path, ()), *body.mentions):
            if not mention.wiki and mention.destination.lower().startswith(("obsidian:", "file:")):
                raise WriteFailure("move_links_unknown", "Local URI requires manual review before moving", path=path)
            old = before.resolve(path, mention)
            new = after.resolve(moved(path), mention)
            if old is None and new is None:
                continue
            affected = (path == source or old is not None and (old.target == source or source in old.candidates)
                        or new is not None and (new.target == target or target in new.candidates))
            if old is not None and old.state is LinkState.UNVERIFIED_FRAGMENT and old.target is None:
                raise WriteFailure("move_links_unknown", "A vault-wide fragment cannot be checked before moving", path=path)
            if not affected and (old is None or old.state is not LinkState.RESOLVED):
                continue
            if old is None or not old.preserves_target(new, moved(old.target)):
                raise WriteFailure("move_link_conflict",
                                   f"Moving the note could change a link target in {path}", path=path)
