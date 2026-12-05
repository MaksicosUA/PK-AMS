from contextlib import contextmanager
from dataclasses import dataclass, replace
import errno
import os
from pathlib import PurePosixPath
import re
import stat
import sys
from typing import Iterator, Protocol

from .config import VaultConfig
from .domain import ARCHIVE_FOLDER, CONTROLS, Diagnostic, NoteSnapshot, NoteState, Severity, TYPE_FOLDERS
from .yaml_codec import YamlCodec


_SERVICE_DOCS = frozenset({"README.md", "AGENTS.md", "CLAUDE.md"})
_REFERENCE_FOLDERS = frozenset({"templates", "attachments"})
STAGING_PREFIX = ".pkams-write-"
_STAGING_NAME = re.compile(re.escape(STAGING_PREFIX) + r"[0-9a-f]{32}\.tmp")


class ReadFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def path_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if (
        "\\" in path or CONTROLS.search(path)
        or any(not part or part.startswith(".") for part in parts)
        or (len(parts[0]) >= 2 and parts[0][1] == ":")
    ):
        raise ReadFailure("unsafe_path", "Expected a visible, relative POSIX path inside the Knowledge Vault")
    return parts


def _is_note(parts: tuple[str, ...]) -> bool:
    return (
        parts[-1].lower().endswith(".md")
        and parts[0] not in _REFERENCE_FOLDERS
        and not (len(parts) == 1 and parts[0] in _SERVICE_DOCS)
    )


@dataclass(frozen=True, slots=True)
class FileStamp:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    links: int

    @classmethod
    def of(cls, info: os.stat_result) -> "FileStamp":
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


@dataclass(frozen=True, slots=True)
class Inventory:
    note_paths: tuple[str, ...]
    entries: dict[str, FileStamp]
    diagnostics: tuple[Diagnostic, ...]


class NoteRepository(Protocol):
    def inventory(self) -> Inventory: ...

    def read_snapshot(self, path: str, *, expected: FileStamp | None = None) -> NoteSnapshot: ...


class MarkdownRepository:
    """Read regular files from a descriptor-anchored Linux filesystem tree."""

    def __init__(self, config: VaultConfig, codec: YamlCodec | None = None):
        if (
            sys.platform != "linux" or not hasattr(os, "O_PATH")
            or os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd
        ):
            raise ReadFailure("unsupported_platform", "Linux descriptor-based reads are required")
        self.config = config
        self.codec = codec if codec is not None else YamlCodec()
        self._directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    @contextmanager
    def _directory(self, initial: int, parts: tuple[str, ...], device: int | None = None) -> Iterator[int]:
        current = os.dup(initial)
        try:
            for part in parts:
                following = os.open(part, self._directory_flags, dir_fd=current)
                os.close(current)
                current = following
                if device is not None and os.fstat(current).st_dev != device:
                    raise ReadFailure("filesystem_boundary", "Path crosses the Knowledge Vault filesystem boundary")
            yield current
        finally:
            os.close(current)

    @contextmanager
    def _root(self) -> Iterator[int]:
        ancestor = os.open("/", self._directory_flags)
        try:
            with self._directory(ancestor, self.config.knowledge_root.parts[1:]) as root:
                yield root
        finally:
            os.close(ancestor)

    @staticmethod
    def _regular(info: os.stat_result, device: int) -> None:
        if stat.S_ISLNK(info.st_mode):
            raise ReadFailure("symbolic_link", "Symbolic links are outside the readable scope")
        if not stat.S_ISREG(info.st_mode):
            raise ReadFailure("special_file", "Only regular files are readable")
        if info.st_dev != device:
            raise ReadFailure("filesystem_boundary", "File is on a different filesystem")
        if info.st_nlink != 1:
            raise ReadFailure("hard_link", "Files with multiple hard links are outside the readable scope")

    def _scan(self, directory: int, parts: tuple[str, ...], device: int,
              entries: dict[str, FileStamp], diagnostics: list[Diagnostic]) -> None:
        try:
            with os.scandir(directory) as children:
                names = sorted(entry.name for entry in children)
        except OSError:
            diagnostics.append(Diagnostic("directory_read", Severity.ERROR, "/".join(parts) or ".",
                                          "Could not enumerate directory"))
            return
        for name in names:
            child = (*parts, name)
            path = "/".join(child)
            if name.startswith("."):
                if _STAGING_NAME.fullmatch(name):
                    diagnostics.append(Diagnostic("staged_write_file", Severity.WARNING, path,
                                                  "Write staging file is active or was left by an interruption"))
                continue
            try:
                path_parts(path)
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if len(child) >= self.config.max_depth:
                        raise ReadFailure("depth_limit", "Directory exceeds the configured depth limit")
                    with self._directory(directory, (name,), device) as nested:
                        opened = os.fstat(nested)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise ReadFailure("changed_during_scan", "Directory changed during inventory")
                        self._scan(nested, child, device, entries, diagnostics)
                else:
                    self._regular(info, device)
                    if child[0] in _REFERENCE_FOLDERS or child[-1].lower().endswith(".md"):
                        entries[path] = FileStamp.of(info)
            except ReadFailure as error:
                diagnostics.append(Diagnostic(error.code, Severity.ERROR, path, str(error)))
            except OSError:
                diagnostics.append(Diagnostic("inventory_entry", Severity.ERROR, path,
                                              "Could not inspect entry or it changed during inventory"))

    def _inventory(self, root: int) -> Inventory:
        entries: dict[str, FileStamp] = {}
        diagnostics: list[Diagnostic] = []
        self._scan(root, (), os.fstat(root).st_dev, entries, diagnostics)
        notes = tuple(path for path in sorted(entries) if _is_note(path_parts(path)))
        return Inventory(notes, entries, tuple(diagnostics))

    def inventory(self) -> Inventory:
        try:
            with self._root() as root:
                return self._inventory(root)
        except OSError:
            raise ReadFailure("vault_root", "Cannot open the configured Knowledge Vault safely") from None

    def _read(
        self, root: int, parts: tuple[str, ...], expected: FileStamp | None = None,
        *, for_update: bool = False,
    ) -> tuple[bytes, os.stat_result]:
        device = os.fstat(root).st_dev
        with self._directory(root, parts[:-1], device) as parent:
            # O_PATH pins the inode without opening a symlink, device or pipe for I/O.
            pinned = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            try:
                info = os.fstat(pinned)
                self._regular(info, device)
                before = FileStamp.of(info)
                if expected is not None and before != expected:
                    raise ReadFailure("changed_during_scan", "File changed since inventory")
                if before.size > self.config.max_document_bytes:
                    raise ReadFailure("document_size", "Markdown exceeds the configured byte limit")
                try:
                    readable = os.open(f"/proc/self/fd/{pinned}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
                except OSError:
                    raise ReadFailure("read_descriptor", "Cannot obtain a safe Linux read descriptor") from None
                with os.fdopen(readable, "rb") as stream:
                    if FileStamp.of(os.fstat(stream.fileno())) != before:
                        raise ReadFailure("changed_during_read", "File changed before the read")
                    if for_update and (info.st_mode & 0o7000 or os.listxattr(stream.fileno())):
                        raise ReadFailure("unsupported_file_metadata",
                                          "Updates require ordinary permissions and no extended file attributes")
                    data = stream.read(self.config.max_document_bytes + 1)
                    if len(data) > self.config.max_document_bytes:
                        raise ReadFailure("document_size", "Markdown exceeds the configured byte limit")
                    if FileStamp.of(os.fstat(stream.fileno())) != before or len(data) != before.size:
                        raise ReadFailure("changed_during_read", "File changed during the read")
            finally:
                os.close(pinned)
        with self._directory(root, parts[:-1], device) as parent:
            try:
                current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                raise ReadFailure("changed_during_read", "File disappeared during the read") from None
            if FileStamp.of(current) != before:
                raise ReadFailure("changed_during_read", "The path changed during the read")
        return data, info

    def decode_snapshot(self, path: str, raw: bytes) -> NoteSnapshot:
        return _check_location(self.codec.decode(path, raw))

    def read_snapshot(self, path: str, *, expected: FileStamp | None = None) -> NoteSnapshot:
        parts = path_parts(path)
        if len(parts) > self.config.max_depth or not _is_note(parts):
            raise ReadFailure("out_of_scope", "Path is outside the readable note catalog")
        try:
            with self._root() as root:
                raw, _ = self._read(root, parts, expected)
        except OSError as error:
            if error.errno == errno.ENOENT:
                raise ReadFailure("not_found", "Note path was not found") from None
            if error.errno in {errno.ENOTDIR, errno.ELOOP}:
                raise ReadFailure("unsafe_path", "A path component is not a regular directory") from None
            raise ReadFailure("file_read", "Could not read note safely") from None
        return self.decode_snapshot(path, raw)


def _check_location(note: NoteSnapshot) -> NoteSnapshot:
    if note.metadata is None:
        return note
    folder = PurePosixPath(note.path).parts[0]
    if (note.state is NoteState.ARCHIVED) != (folder == ARCHIVE_FOLDER):
        issue = Diagnostic("archive_location", Severity.ERROR, note.path, "Archived status and archive folder must agree")
        return replace(note, state=NoteState.INVALID, diagnostics=(*note.diagnostics, issue))
    if note.state is not NoteState.ARCHIVED and folder != TYPE_FOLDERS[note.metadata.type]:
        issue = Diagnostic("unexpected_folder", Severity.WARNING, note.path, "Note is outside the usual folder for its type")
        return replace(note, diagnostics=(*note.diagnostics, issue))
    return note
