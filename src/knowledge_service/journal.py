from contextlib import contextmanager
from hashlib import sha256
import json
import os
import stat
from typing import Annotated, Iterator, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .domain import ARCHIVE_FOLDER
from .repository import FileStamp, MarkdownRepository, ReadFailure, path_parts
from .write_storage import WriteFailure, _rename_noreplace, _verified_stage, _write_all


_PENDING = "pending.json"
_LIMIT = 64 * 1024
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class MoveIntent(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    format_version: Literal[1] = 1
    operation_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    action: Literal["archive", "restore"]
    source: str
    target: str
    source_revision: Revision
    target_revision: Revision
    source_stamp: FileStamp
    stage_stamp: FileStamp
    vault_device: int
    vault_inode: int
    note_id: str
    file_mode: Annotated[int, Field(ge=0, le=0o777)]
    file_uid: Annotated[int, Field(ge=0)]
    file_gid: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def validate_paths(self):
        try:
            source, target = path_parts(self.source), path_parts(self.target)
        except ReadFailure:
            raise ValueError("Unsafe recovery path") from None
        if (source == target or len(source) < 2 or len(target) < 2
                or not all(p[-1].endswith(".md") for p in (source, target))
                or not self.note_id or UUID(hex=self.operation_id).version != 4):
            raise ValueError("Invalid recovery operation")
        archived = (source[0] == ARCHIVE_FOLDER, target[0] == ARCHIVE_FOLDER)
        if archived != ((False, True) if self.action == "archive" else (True, False)):
            raise ValueError("Recovery paths do not match the operation")
        if (self.source_stamp.links != 1 or self.stage_stamp.links != 1
                or self.source_stamp.device != self.vault_device or self.stage_stamp.device != self.vault_device):
            raise ValueError("Invalid recorded file identity")
        return self


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate journal keys")
    return result


def _encode(intent: MoveIntent) -> bytes:
    data = intent.model_dump(mode="json")
    return _canonical({"intent": data, "sha256": sha256(_canonical(data)).hexdigest()}) + b"\n"


def _decode(raw: bytes) -> MoveIntent:
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique_pairs)
        if type(envelope) is not dict or set(envelope) != {"intent", "sha256"}:
            raise ValueError("Invalid envelope")
        data = _canonical(envelope["intent"])
        if envelope["sha256"] != sha256(data).hexdigest():
            raise ValueError("Invalid intent checksum")
        return MoveIntent.model_validate_json(data)
    except (ValueError, TypeError, RecursionError):
        raise WriteFailure("recovery_journal_invalid", "Journal validation failed; preserve its files for manual review") from None


class RecoveryJournal:
    """One immutable pending record, with durable terminal records, per configured Vault."""

    def __init__(self, repository: MarkdownRepository, root: int):
        self.repository = repository
        self.root = root
        self.identity = os.fstat(root)
        knowledge = repository.config.knowledge_root
        key = sha256(os.fsencode(knowledge)).hexdigest()
        self.path = knowledge.parent.parent / f".pkams-recovery-{key}"

    def require_write_scope(self) -> None:
        if self.path.is_relative_to(self.repository.config.obsidian_root):
            raise WriteFailure("recovery_scope", "The canonical recovery directory must be outside the Obsidian root")

    @contextmanager
    def _directory(self, *, create: bool = False) -> Iterator[int | None]:
        # Walk through trusted directory descriptors, with the repository's no-symlink policy.
        flags = self.repository._directory_flags
        try:
            base = os.open("/", flags)
            try:
                with self.repository._directory(base, self.path.parent.parts[1:]) as parent:
                    if create:
                        try:
                            os.mkdir(self.path.name, 0o700, dir_fd=parent)
                        except FileExistsError:
                            pass
                    try:
                        directory = os.open(self.path.name, flags, dir_fd=parent)
                    except FileNotFoundError:
                        if create:
                            raise
                        yield None
                        return
                    try:
                        info = os.fstat(directory)
                        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                            raise WriteFailure("recovery_journal_unsafe", "Journal directory must be owned by the caller with mode 0700")
                        if create:
                            os.fsync(parent)
                        yield directory
                    finally:
                        os.close(directory)
            finally:
                os.close(base)
        except OSError as error:
            raise WriteFailure("recovery_journal_io", "Could not safely access or synchronize the recovery journal") from error

    @staticmethod
    def _read(directory: int) -> MoveIntent | None:
        try:
            descriptor = os.open(_PENDING, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > _LIMIT):
                raise WriteFailure("recovery_journal_unsafe", "Pending record has unsafe attributes")
            readable = os.open(f"/proc/self/fd/{descriptor}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
            with os.fdopen(readable, "rb") as stream:
                raw = stream.read(_LIMIT + 1)
                stamp = FileStamp.of(info)
                observed = os.stat(_PENDING, dir_fd=directory, follow_symlinks=False)
                if (len(raw) > _LIMIT or len(raw) != info.st_size or FileStamp.of(os.fstat(stream.fileno())) != stamp
                        or FileStamp.of(observed) != stamp):
                    raise WriteFailure("recovery_journal_unsafe", "Pending record changed while being read")
        finally:
            os.close(descriptor)
        return _decode(raw)

    def pending(self) -> MoveIntent | None:
        with self._directory() as directory:
            intent = self._read(directory) if directory is not None else None
        if intent is not None and (intent.vault_device, intent.vault_inode) != (self.identity.st_dev, self.identity.st_ino):
            raise WriteFailure("recovery_vault_mismatch", "Pending operation belongs to another Vault identity")
        return intent

    def require_clear(self) -> None:
        if (intent := self.pending()) is not None:
            raise WriteFailure("recovery_required", "Resolve the pending move before starting another mutation",
                               operation_id=intent.operation_id)

    def prepare(self, intent: MoveIntent) -> None:
        self.require_write_scope()
        data = _encode(intent)
        if len(data) > _LIMIT:
            raise WriteFailure("recovery_journal_size", "Recovery intent exceeds the journal size limit")
        staging = f".intent-{intent.operation_id}.tmp"
        with self._directory(create=True) as directory:
            if directory is None:
                raise WriteFailure("recovery_journal_io", "Journal directory is unavailable")
            descriptor = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=directory)
            published = False
            try:
                try:
                    os.fchmod(descriptor, 0o600)
                    _write_all(descriptor, data)
                    os.fsync(descriptor)
                    stamp = _verified_stage(descriptor, len(data), sha256(data).hexdigest())
                finally:
                    os.close(descriptor)
                if FileStamp.of(os.stat(staging, dir_fd=directory, follow_symlinks=False)) != stamp:
                    raise WriteFailure("recovery_journal_changed", "The staged intent changed before publication")
                _rename_noreplace(directory, staging, _PENDING)
                published = True
                os.fsync(directory)
                if self._read(directory) != intent:
                    raise WriteFailure("recovery_journal_changed", "Published intent could not be verified")
            finally:
                if not published:
                    try:
                        os.unlink(staging, dir_fd=directory)
                    except OSError:
                        pass

    def finish(self, intent: MoveIntent, result: Literal["completed", "cancelled"]) -> None:
        self.require_write_scope()
        with self._directory() as directory:
            if directory is None or self._read(directory) != intent:
                raise WriteFailure("recovery_journal_changed", "The pending intent is missing or has changed")
            _rename_noreplace(directory, _PENDING, f"{result}-{intent.operation_id}.json")
            os.fsync(directory)

    def sync_pending(self, intent: MoveIntent) -> None:
        self.require_write_scope()
        with self._directory() as directory:
            if directory is None or self._read(directory) != intent:
                raise WriteFailure("recovery_journal_changed", "The pending intent is missing or has changed")
            os.fsync(directory)
