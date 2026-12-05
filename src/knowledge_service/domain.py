from dataclasses import dataclass
from datetime import date
from enum import StrEnum
import re
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator


NoteType = Literal["idea", "project", "task", "research", "knowledge", "decision", "experiment", "daily", "inbox"]
Priority = Literal["low", "medium", "high"]

TYPE_FOLDERS: dict[str, str] = {
    "idea": "01_ideas",
    "project": "02_projects",
    "task": "03_tasks",
    "research": "04_research",
    "knowledge": "05_knowledge",
    "decision": "06_decisions",
    "experiment": "07_experiments",
    "daily": "08_daily",
    "inbox": "00_inbox",
}
STATUSES: dict[str, tuple[str, ...]] = {
    "idea": ("new", "evaluating", "accepted", "rejected"),
    "project": ("planned", "active", "on_hold", "completed", "cancelled"),
    "task": ("todo", "in_progress", "blocked", "done", "cancelled"),
    "research": ("planned", "in_progress", "completed", "cancelled"),
    "knowledge": ("draft", "verified", "outdated"),
    "decision": ("proposed", "accepted", "rejected", "superseded"),
    "experiment": ("planned", "running", "completed", "cancelled"),
    "daily": ("open", "closed"),
    "inbox": ("new", "triaged"),
}
ARCHIVE_FOLDER = "09_archive"
ARCHIVE_FIELDS = frozenset({"archived_on", "archived_from_status", "archive_reason"})
TYPE_FIELDS = frozenset({"priority", "target_date", "due", "assignee", "sources", "decided_on", "supersedes", "metrics"})
WIKILINK = re.compile(r"\[\[(?P<target>[^\[\]\r\n|]+)(?:\|[^\[\]\r\n]+)?\]\]")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def one_line(value: str) -> str:
    if not value.strip() or CONTROLS.search(value):
        raise ValueError("Expected non-empty single-line text")
    return value


def wiki_link(value: str) -> str:
    one_line(value)
    match = WIKILINK.fullmatch(value)
    if match is None or not match["target"].split("#", 1)[0].strip():
        raise ValueError("Expected a wikilink to a note")
    return value


def tag(value: str) -> str:
    one_line(value)
    if value.startswith("#") or any(char.isspace() for char in value):
        raise ValueError("Expected an Obsidian tag without leading # or whitespace")
    if value.isnumeric():
        raise ValueError("An Obsidian tag must contain a non-numeric character")
    return value


def absolute_url(value: str) -> str:
    one_line(value)
    if any(char.isspace() for char in value) or "\\" in value:
        raise ValueError("Expected an absolute URL without whitespace")
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and not parts.hostname:
            raise ValueError
        if not parts.scheme or not (parts.netloc or parts.path):
            raise ValueError
        if parts.netloc:
            _ = parts.port
    except ValueError:
        raise ValueError("Expected a valid absolute URL") from None
    return value


LineText = Annotated[str, AfterValidator(one_line)]
WikiLink = Annotated[str, AfterValidator(wiki_link)]
Tag = Annotated[str, AfterValidator(tag)]
SourceUrl = Annotated[str, AfterValidator(absolute_url)]


class Metadata(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow", frozen=True)

    schema_version: Literal["1.0"]
    id: str
    type: NoteType
    title: LineText
    status: str
    created: date
    updated: date
    author: str
    projects: list[WikiLink]
    related: list[WikiLink]
    tags: list[Tag]
    archived_on: date | None = None
    archived_from_status: str | None = None
    archive_reason: str | None = None

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        return one_line(value) if value else value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str, info: ValidationInfo) -> str:
        kind = info.data.get("type")
        if kind in STATUSES and value not in (*STATUSES[kind], "archived"):
            raise ValueError("Status is outside the enum for this document type")
        return value

    @field_validator(
        "priority", "assignee", "sources", "supersedes", "metrics", "archive_reason",
        mode="before", check_fields=False,
    )
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("Omit this optional field or supply its declared value type")
        return value

    @model_validator(mode="after")
    def check_dates_and_archive(self) -> Self:
        misplaced = TYPE_FIELDS.intersection(self.model_extra or {})
        if misplaced:
            raise ValueError("Schema fields outside this type: " + ", ".join(sorted(misplaced)))
        if self.updated < self.created:
            raise ValueError("updated precedes created")
        if self.status == "archived":
            if not self.id:
                raise ValueError("Archived notes require an assigned ID")
            if self.archived_from_status not in STATUSES[self.type]:
                raise ValueError("archived_from_status must be a status of the original type")
            if self.archived_on is None or not self.created <= self.archived_on <= self.updated:
                raise ValueError("archived_on must be between created and updated")
        elif self.model_fields_set & ARCHIVE_FIELDS:
            raise ValueError("Archive fields apply only to status archived")
        return self


class IdeaMetadata(Metadata):
    type: Literal["idea"]
    priority: Priority | None = None


class ProjectMetadata(Metadata):
    type: Literal["project"]
    target_date: date | None = None


class TaskMetadata(Metadata):
    type: Literal["task"]
    priority: Priority | None = None
    due: date | None = None
    assignee: str | None = None


class ResearchMetadata(Metadata):
    type: Literal["research"]
    sources: list[SourceUrl] | None = None


class KnowledgeMetadata(Metadata):
    type: Literal["knowledge"]
    sources: list[SourceUrl] | None = None


class DecisionMetadata(Metadata):
    type: Literal["decision"]
    decided_on: date | None = None
    supersedes: list[WikiLink] | None = None


class ExperimentMetadata(Metadata):
    type: Literal["experiment"]
    metrics: list[LineText] | None = None


class DailyMetadata(Metadata):
    type: Literal["daily"]


class InboxMetadata(Metadata):
    type: Literal["inbox"]


NoteMetadataV1 = Annotated[
    IdeaMetadata | ProjectMetadata | TaskMetadata | ResearchMetadata | KnowledgeMetadata
    | DecisionMetadata | ExperimentMetadata | DailyMetadata | InboxMetadata,
    Field(discriminator="type"),
]


class NoteState(StrEnum):
    LEGACY = "legacy"
    DRAFT = "draft"
    REGISTERED = "registered"
    ARCHIVED = "archived"
    INVALID = "invalid"
    UNSUPPORTED_VERSION = "unsupported_version"


class Severity(StrEnum):
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    severity: Severity
    path: str
    message: str
    field: str | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class NoteSnapshot:
    path: str
    revision: str
    state: NoteState
    body: str | None
    body_start_line: int = 1
    metadata: Metadata | None = None
    id_hint: str | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
