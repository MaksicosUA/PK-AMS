from collections.abc import Callable
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
import errno
import fcntl
from hashlib import sha256
from math import isfinite
import os
import re
import stat
from time import monotonic, sleep
from typing import Iterator, Literal
from uuid import uuid4

from .domain import ARCHIVE_FOLDER, NoteSnapshot, TYPE_FOLDERS
from .links import folded
from .repository import FileStamp, Inventory, MarkdownRepository, ReadFailure, STAGING_PREFIX, path_parts


_REVISION = re.compile(r"[0-9a-f]{64}")
_WRITE_FOLDERS = frozenset(TYPE_FOLDERS.values())
_RENAME_NOREPLACE = 1
AGENT_FEEDS = "agent-feeds"
SCOPED_ARCHIVE = (ARCHIVE_FOLDER, AGENT_FEEDS)
ScopeArea = Literal["active", "archive", "any"]


class WriteFailure(ReadFailure):
    def __init__(
        self, code: str, message: str, *, current_revision: str | None = None,
        candidate_revision: str | None = None, path: str | None = None, operation_id: str | None = None,
    ):
        super().__init__(code, message)
        self.current_revision = current_revision
        self.candidate_revision = candidate_revision
        self.path = path
        self.operation_id = operation_id


class CommitUnknown(WriteFailure):
    def __init__(self, path: str, candidate_revision: str, operation_id: str | None = None):
        message = ("Move may be incomplete; inspect the recovery journal before retrying" if operation_id
                   else "Publication may have occurred; read the current revision before retrying")
        super().__init__("commit_unknown", message, candidate_revision=candidate_revision, path=path,
                         operation_id=operation_id)


def scope_parts(scope: str) -> tuple[str, ...]:
    """Validate one Scoped Writer folder: an active PK & AMS folder followed by the agent-feeds segment."""
    try:
        parts = path_parts(scope) if type(scope) is str else ()
    except ReadFailure:
        parts = ()
    if len(parts) < 2 or parts[0] not in _WRITE_FOLDERS or parts[1] != AGENT_FEEDS:
        raise WriteFailure("invalid_scope", "A scope must be <active folder>/agent-feeds[/...] inside the Vault")
    return parts


def _within(parts: tuple[str, ...], prefix: tuple[str, ...]) -> bool:
    # Exact, case-sensitive segment comparison: a folded or look-alike segment is outside the scope.
    return len(parts) > len(prefix) and parts[:len(prefix)] == prefix


@dataclass(frozen=True, slots=True)
class WritePolicy:
    enabled: bool = False
    external_writers_stopped: bool = False
    lock_timeout: float = 5.0
    scopes: tuple[str, ...] = ()
    _scope_parts: tuple[tuple[str, ...], ...] = field(default=(), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isfinite(self.lock_timeout) or self.lock_timeout < 0:
            raise ValueError("Lock timeout must be finite and non-negative")
        if type(self.scopes) is not tuple:
            raise WriteFailure("invalid_scope", "Scopes must be given as a tuple of paths")
        object.__setattr__(self, "_scope_parts", tuple(scope_parts(scope) for scope in self.scopes))

    @property
    def scoped(self) -> bool:
        return bool(self._scope_parts)

    def check(self, dry_run: bool) -> None:
        if dry_run:
            return
        if not self.enabled:
            raise WriteFailure("read_only", "Write Mode is disabled")
        if not self.scoped and not self.external_writers_stopped:
            raise WriteFailure("external_writers", "Stop Obsidian and all other writers before entering Write Mode")

    def allows(self, parts: tuple[str, ...], area: ScopeArea) -> bool:
        if not self.scoped:
            return True
        active = any(_within(parts, scope) for scope in self._scope_parts)
        archived = _within(parts, SCOPED_ARCHIVE)
        return active if area == "active" else archived if area == "archive" else active or archived

    def require(self, path: str, area: ScopeArea) -> None:
        if self.scoped and not self.allows(path_parts(path), area):
            raise WriteFailure("scope_denied", "The path is outside the Scoped Writer folders", path=path)

    def refuse_scoped(self, operation: str, path: str | None = None) -> None:
        if self.scoped:
            raise WriteFailure("scope_denied", f"Scoped Writer mode does not allow {operation}", path=path)


def _lock(root: int, *, exclusive: bool, timeout: float) -> None:
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = monotonic() + timeout
    while True:
        try:
            fcntl.flock(root, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise WriteFailure("lock_timeout", "Timed out waiting for the Vault lock") from None
            sleep(min(0.025, remaining))


def _failure(error: OSError, path: str | None = None) -> WriteFailure:
    if error.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
        return WriteFailure("permission_denied", "Filesystem denied the write operation", path=path)
    if error.errno in {errno.ENOSPC, errno.EDQUOT}:
        return WriteFailure("no_space", "Insufficient disk space or filesystem quota", path=path)
    if error.errno == errno.EEXIST:
        return WriteFailure("already_exists", "Destination already exists", path=path)
    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
        return WriteFailure("unsafe_path", "A path component is not a safe directory", path=path)
    if error.errno == errno.ENOENT:
        return WriteFailure("not_found", "The note or its parent directory does not exist", path=path)
    return WriteFailure("filesystem_write", "Filesystem operation failed before publication", path=path)


def _rename_noreplace(parent: int, source: str, target: str) -> None:
    # Linux renameat2 publishes one directory entry with no overwrite or twin hard link.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise WriteFailure("atomic_create_unsupported", "libc does not provide renameat2") from None
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(source), parent, os.fsencode(target), _RENAME_NOREPLACE) != 0:
        error = ctypes.get_errno()
        if error in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
            raise WriteFailure("atomic_create_unsupported", "The filesystem lacks atomic no-overwrite creation")
        raise OSError(error, os.strerror(error))


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _owns_temp(parent: int, name: str, identity: tuple[int, int]) -> bool:
    try:
        return _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) == identity
    except OSError:
        return False


def _write_all(descriptor: int, data: bytes) -> None:
    pending = memoryview(data)
    while pending:
        count = os.write(descriptor, pending)
        if count <= 0:
            raise OSError(errno.EIO, "A write made no progress")
        pending = pending[count:]


def _verified_stage(descriptor: int, size: int, revision: str) -> FileStamp:
    before = FileStamp.of(os.fstat(descriptor))
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = sha256()
    remaining = size + 1
    while remaining:
        chunk = os.read(descriptor, min(remaining, 64 * 1024))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    after = FileStamp.of(os.fstat(descriptor))
    if before != after or before.size != size or remaining != 1 or digest.hexdigest() != revision:
        raise WriteFailure("staging_integrity", "Staged bytes differ from the validated candidate")
    return after


@dataclass(frozen=True, slots=True)
class CurrentFile:
    raw: bytes
    info: os.stat_result


@dataclass(frozen=True, slots=True)
class MovePublication:
    operation_id: str
    origin: CurrentFile
    prepare: Callable[[FileStamp], None]


def move_staging_name(operation_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
        raise WriteFailure("invalid_operation_id", "Invalid staging operation identifier")
    return STAGING_PREFIX + operation_id + ".tmp"


class WriteSession:
    def __init__(self, repository: MarkdownRepository, root: int, *, dry_run: bool, policy: WritePolicy | None = None):
        self.repository = repository
        self.root = root
        self.dry_run = dry_run
        self.policy = policy if policy is not None else WritePolicy()
        self._active = True
        self._device = os.fstat(root).st_dev

    def close(self) -> None:
        self._active = False

    def inventory(self) -> Inventory:
        if not self._active:
            raise WriteFailure("closed_session", "The Vault write session is closed")
        return self.repository._inventory(self.root)

    def read_from_inventory(self, path: str, expected: FileStamp) -> NoteSnapshot:
        if not self._active:
            raise WriteFailure("closed_session", "The Vault write session is closed")
        raw, _ = self.repository._read(self.root, path_parts(path), expected)
        return self.repository.decode_snapshot(path, raw)

    def _parts(self, path: str, *, allow_archive: bool = False) -> tuple[str, ...]:
        if not self._active:
            raise WriteFailure("closed_session", "The Vault write session is closed")
        parts = path_parts(path)
        if (
            len(parts) < 2 or len(parts) > self.repository.config.max_depth
            or (parts[0] not in _WRITE_FOLDERS and not (allow_archive and parts[0] == ARCHIVE_FOLDER))
            or not parts[-1].endswith(".md") or parts[-1].lower().endswith(".md.md")
        ):
            raise WriteFailure("write_scope", "Write paths must be Markdown notes in active PK & AMS folders", path=path)
        return parts

    def _scoped(self, path: str, area: ScopeArea, *, allow_archive: bool = False) -> tuple[str, ...]:
        # Storage backstop for Scoped Writer mode: every file operation re-checks its folder.
        parts = self._parts(path, allow_archive=allow_archive)
        if not self.policy.allows(parts, area):
            raise WriteFailure("scope_denied", "The path is outside the Scoped Writer folders", path=path)
        return parts

    def ensure_absent(self, path: str, *, allow_archive: bool = False) -> None:
        parts = self._scoped(path, "any", allow_archive=allow_archive)
        try:
            with self.repository._directory(self.root, parts[:-1], self._device) as parent:
                self._check_absent(parent, parts[-1])
        except OSError as error:
            raise _failure(error, path) from None

    @staticmethod
    def _check_absent(parent: int, name: str) -> None:
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            with os.scandir(parent) as names:
                if any(folded(entry.name) == folded(name) for entry in names):
                    raise WriteFailure("name_collision", "A filename collides under case or Unicode normalization")
        else:
            raise WriteFailure("already_exists", "Destination already exists")

    def current(self, path: str, expected_revision: str, *, allow_archive: bool = False) -> CurrentFile:
        parts = self._scoped(path, "active", allow_archive=allow_archive)
        if not _REVISION.fullmatch(expected_revision):
            raise WriteFailure("invalid_revision", "Expected a lowercase SHA-256 revision", path=path)
        try:
            raw, info = self.repository._read(self.root, parts, for_update=True)
        except OSError as error:
            raise _failure(error, path) from None
        current_revision = sha256(raw).hexdigest()
        if current_revision != expected_revision:
            raise WriteFailure("revision_conflict", "The note has changed since it was read",
                               current_revision=current_revision, path=path)
        return CurrentFile(raw, info)

    def _check_parent(self, parts: tuple[str, ...], parent: int) -> None:
        with self.repository._root() as reopened:
            if _identity(os.fstat(reopened)) != _identity(os.fstat(self.root)):
                raise WriteFailure("path_changed", "The configured Vault root was replaced")
            with self.repository._directory(reopened, parts[:-1], self._device) as current:
                if _identity(os.fstat(current)) != _identity(os.fstat(parent)):
                    raise WriteFailure("path_changed", "The destination directory was replaced")

    def publish(
        self, path: str, data: bytes, *, previous: CurrentFile | None = None,
        move: MovePublication | None = None,
    ) -> str:
        if move is not None and previous is not None:
            raise WriteFailure("invalid_move", "Move publication cannot replace a destination")
        if previous is not None and self.policy.scoped:
            raise WriteFailure("scope_denied", "Scoped Writer mode cannot replace an existing note", path=path)
        parts = self._scoped(path, "archive" if move is not None else "active", allow_archive=move is not None)
        if self.dry_run:
            raise WriteFailure("read_only", "A dry-run session cannot publish files")
        if len(data) > self.repository.config.max_document_bytes:
            raise WriteFailure("document_size", "Markdown exceeds the configured byte limit", path=path)
        revision = sha256(data).hexdigest()
        try:
            with self.repository._directory(self.root, parts[:-1], self._device) as parent:
                self._publish(parent, parts, path, data, revision, previous, move)
        except OSError as error:
            raise _failure(error, path) from None
        return revision

    def _publish(
        self, parent: int, parts: tuple[str, ...], path: str, data: bytes,
        revision: str, previous: CurrentFile | None, move: MovePublication | None,
    ) -> None:
        name = parts[-1]
        if previous is None:
            self._check_absent(parent, name)
        temporary = move_staging_name(move.operation_id if move else uuid4().hex)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        identity = None
        attempted = published = retained_for_recovery = False
        try:
            descriptor = os.open(temporary, flags, 0o600, dir_fd=parent)
            try:
                info = os.fstat(descriptor)
                identity = _identity(info)
                if os.listxattr(descriptor):
                    raise WriteFailure("unsupported_file_metadata", "Staging file inherited extended attributes")
                _write_all(descriptor, data)
                attributes = move.origin if move is not None else previous
                if attributes is not None:
                    original = attributes.info
                    if (info.st_uid, info.st_gid) != (original.st_uid, original.st_gid):
                        os.fchown(descriptor, original.st_uid, original.st_gid)
                    os.fchmod(descriptor, stat.S_IMODE(original.st_mode))
                os.fsync(descriptor)
                stage = _verified_stage(descriptor, len(data), revision)
            finally:
                os.close(descriptor)
            if previous is not None:
                current = self.current(path, sha256(previous.raw).hexdigest())
                if FileStamp.of(current.info) != FileStamp.of(previous.info):
                    raise WriteFailure("path_changed", "The file identity or attributes changed before publication")
            self._check_parent(parts, parent)
            if FileStamp.of(os.stat(temporary, dir_fd=parent, follow_symlinks=False)) != stage:
                raise WriteFailure("path_changed", "Staging file changed before publication")
            if move is not None:
                os.fsync(parent)
                retained_for_recovery = True
                move.prepare(stage)
                self._check_parent(parts, parent)
                if FileStamp.of(os.stat(temporary, dir_fd=parent, follow_symlinks=False)) != stage:
                    raise WriteFailure("path_changed", "Staging file changed after the move intent was recorded")
            attempted = True
            if previous is None:
                _rename_noreplace(parent, temporary, name)
            else:
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            published = True
            os.fsync(parent)
            self._check_parent(parts, parent)
            observed, info = self.repository._read(self.root, parts)
            if _identity(info) != identity or sha256(observed).hexdigest() != revision:
                raise CommitUnknown(path, revision, move.operation_id if move else None)
        except BaseException as error:
            if published or (attempted and identity is not None and not _owns_temp(parent, temporary, identity)):
                if isinstance(error, CommitUnknown):
                    raise
                raise CommitUnknown(path, revision, move.operation_id if move else None) from error
            raise
        finally:
            if (not retained_for_recovery and not published and identity is not None
                    and _owns_temp(parent, temporary, identity)):
                try:
                    os.unlink(temporary, dir_fd=parent)
                except OSError:
                    # An unremovable staging file stays hidden and will be reported by audit.
                    pass

    def inspect_move_file(self, path: str, *, stage_of: str | None = None) -> CurrentFile | None:
        parts = self._scoped(path, "any", allow_archive=True)
        if stage_of is not None:
            parts = (*parts[:-1], move_staging_name(stage_of))
        try:
            with self.repository._directory(self.root, parts[:-1], self._device) as parent:
                self._check_parent(parts, parent)
                try:
                    initial = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return None
                data, info = self.repository._read(self.root, parts, FileStamp.of(initial), for_update=True)
                return CurrentFile(data, info)
        except OSError as error:
            raise _failure(error, path) from None

    def sync_move_parent(self, path: str) -> None:
        parts = self._scoped(path, "any", allow_archive=True)
        if self.dry_run:
            raise WriteFailure("read_only", "A dry-run session cannot synchronize a move")
        with self.repository._directory(self.root, parts[:-1], self._device) as parent:
            self._check_parent(parts, parent)
            os.fsync(parent)

    def remove_verified_move_file(self, path: str, expected: CurrentFile, *, stage_of: str | None = None) -> None:
        # Only a move source in an active scope may be removed; a staging file is verified by its recorded stamp.
        parts = self._scoped(path, "any" if stage_of is not None else "active", allow_archive=True)
        if self.dry_run:
            raise WriteFailure("read_only", "A dry-run session cannot complete a move")
        if stage_of is not None:
            parts = (*parts[:-1], move_staging_name(stage_of))
        expected_stamp = FileStamp.of(expected.info)
        with self.repository._directory(self.root, parts[:-1], self._device) as parent:
            raw, _ = self.repository._read(self.root, parts, expected_stamp, for_update=True)
            self._check_parent(parts, parent)
            observed = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if FileStamp.of(observed) != expected_stamp or sha256(raw).digest() != sha256(expected.raw).digest():
                raise WriteFailure("path_changed", "A move file no longer matches its verified state", path=path)
            os.unlink(parts[-1], dir_fd=parent)
            os.fsync(parent)


class SafeWriter:
    def __init__(self, repository: MarkdownRepository, policy: WritePolicy | None = None):
        self.repository = repository
        self.policy = policy if policy is not None else WritePolicy()

    def session(self, *, dry_run: bool = False):
        return self._session(dry_run=dry_run, recovery=False)

    def recovery_session(self, *, dry_run: bool = False):
        return self._session(dry_run=dry_run, recovery=True)

    @contextmanager
    def _session(self, *, dry_run: bool, recovery: bool) -> Iterator[WriteSession]:
        self.policy.check(dry_run)
        try:
            with self.repository._root() as root:
                _lock(root, exclusive=not dry_run, timeout=self.policy.lock_timeout)
                if not recovery or not dry_run:
                    from .journal import RecoveryJournal

                    journal = RecoveryJournal(self.repository, root)
                    if not dry_run:
                        journal.require_write_scope()
                    if not recovery:
                        journal.require_clear()
                session = WriteSession(self.repository, root, dry_run=dry_run, policy=self.policy)
                try:
                    yield session
                finally:
                    session.close()
        except OSError as error:
            raise _failure(error) from None
