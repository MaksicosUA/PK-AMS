from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from math import isfinite
import re

from pydantic import TypeAdapter, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent, DocumentStartEvent, ScalarEvent
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .domain import Diagnostic, Metadata, NoteMetadataV1, NoteSnapshot, NoteState, Severity, STATUSES, TYPE_FIELDS, one_line


_ADAPTER = TypeAdapter(NoteMetadataV1)
_CLOSE = re.compile(r"^---\r?$", re.MULTILINE)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_VARIABLE = re.compile(r"{{(?:title|date|time)(?::[^{}]*)?}}", re.IGNORECASE)
_TAG = "tag:yaml.org,2002:"
_ALLOWED_TAGS = frozenset(_TAG + kind for kind in ("str", "bool", "int", "float", "null", "timestamp", "map", "seq"))
_EXTRA_DATES = {"project": "target_date", "task": "due", "decision": "decided_on"}
_SCHEMA_FIELDS = Metadata.model_fields.keys() | TYPE_FIELDS
_VALIDATION_MESSAGES = {
    "union_tag_invalid": "Unsupported document type",
    "union_tag_not_found": "Document type is required",
    "missing": "Required metadata field is missing",
    "string_type": "Expected text",
    "list_type": "Expected a list",
    "date_type": "Expected a calendar date",
    "literal_error": "Value is outside the allowed values for this field",
}


class InvalidFrontmatter(ValueError):
    def __init__(self, code: str, message: str, line: int | None = None, field: str | None = None):
        super().__init__(message)
        self.code = code
        self.line = line
        self.field = field


@dataclass(frozen=True, slots=True)
class _DocumentParts:
    header: str | None
    body: str
    body_start_line: int = 1


def _split(text: str) -> _DocumentParts:
    first, newline, rest = text.partition("\n")
    if first.removesuffix("\r") != "---":
        if first.strip() == "---":
            raise InvalidFrontmatter("frontmatter_delimiter", "Opening YAML delimiter must be exactly ---", 1)
        return _DocumentParts(None, text)
    closing = _CLOSE.search(rest) if newline else None
    if closing is None:
        raise InvalidFrontmatter("frontmatter_unclosed", "The YAML block has no closing --- line", 1)
    header = rest[:closing.start()]
    body = rest[closing.end():].removeprefix("\n")
    return _DocumentParts(header, body, header.count("\n") + 3)


def _new_yaml() -> YAML:
    parser = YAML(typ="safe", pure=True)
    parser.version = (1, 2)
    parser.allow_duplicate_keys = False
    return parser


def _line(node: Node) -> int:
    return node.start_mark.line + 2


def _check_nodes(node: Node) -> None:
    if node.tag not in _ALLOWED_TAGS:
        raise InvalidFrontmatter("yaml_tag", "This YAML value type is not supported", _line(node))
    if isinstance(node, MappingNode):
        seen = set()
        for key, value in node.value:
            if key.tag == _TAG + "merge":
                raise InvalidFrontmatter("yaml_merge", "YAML merge keys are disabled", _line(key))
            if not isinstance(key, ScalarNode) or key.tag != _TAG + "str":
                raise InvalidFrontmatter("yaml_key_type", "YAML mapping keys must be strings", _line(key))
            if key.value in seen:
                raise InvalidFrontmatter("yaml_duplicate_key", "Duplicate YAML mapping key", _line(key))
            seen.add(key.value)
            _check_nodes(value)
    elif isinstance(node, SequenceNode):
        for value in node.value:
            _check_nodes(value)
    elif isinstance(node, ScalarNode) and _VARIABLE.search(node.value):
        raise InvalidFrontmatter("template_variable", "Unexpanded Obsidian variable in YAML", _line(node))


def _check_finite(value: object) -> None:
    if isinstance(value, float) and not isfinite(value):
        raise InvalidFrontmatter("yaml_nonfinite", "Non-finite YAML numbers are not supported")
    if isinstance(value, dict):
        for item in value.values():
            _check_finite(item)
    elif isinstance(value, list):
        for item in value:
            _check_finite(item)


def _id_hint(root: MappingNode) -> str | None:
    matches = [value for key, value in root.value if isinstance(key, ScalarNode)
               and key.tag == _TAG + "str" and key.value == "id"]
    if len(matches) != 1 or not isinstance(matches[0], ScalarNode):
        return None
    value = matches[0]
    if value.tag != _TAG + "str" or _VARIABLE.search(value.value):
        return None
    try:
        return one_line(value.value)
    except ValueError:
        return None


class YamlCodec:
    """Decode a bounded Markdown snapshot without creating or updating files."""

    def __init__(
        self, *, max_frontmatter_bytes: int = 64 * 1024, max_nodes: int = 4096, max_depth: int = 24,
    ):
        if min(max_frontmatter_bytes, max_nodes, max_depth) < 1 or max_depth > 64:
            raise ValueError("YAML limits must be positive and depth at most 64")
        self.max_frontmatter_bytes = max_frontmatter_bytes
        self.max_nodes = max_nodes
        self.max_depth = max_depth

    def _mapping(self, header: str) -> MappingNode:
        if len(header.encode("utf-8")) > self.max_frontmatter_bytes:
            raise InvalidFrontmatter("yaml_size", "YAML exceeds the configured byte limit", 2)
        count = depth = documents = 0
        for event in _new_yaml().parse(header):
            line = event.start_mark.line + 2
            if isinstance(event, DocumentStartEvent):
                documents += 1
                if documents > 1 or event.explicit or event.version not in {None, (1, 2)}:
                    raise InvalidFrontmatter("yaml_document", "Expected one implicit YAML 1.2 document", line)
            if isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None:
                raise InvalidFrontmatter("yaml_alias", "YAML anchors and aliases are disabled", line)
            if getattr(event, "tag", None) is not None:
                raise InvalidFrontmatter("yaml_tag", "Explicit YAML tags are disabled", line)
            if isinstance(event, (ScalarEvent, CollectionStartEvent)):
                count += 1
            if isinstance(event, CollectionStartEvent):
                depth += 1
            elif isinstance(event, CollectionEndEvent):
                depth -= 1
            if count > self.max_nodes or depth > self.max_depth:
                raise InvalidFrontmatter("yaml_complexity", "YAML exceeds the node or depth limit", line)

        root = _new_yaml().compose(header)
        if not isinstance(root, MappingNode):
            raise InvalidFrontmatter("yaml_mapping", "Expected a YAML mapping", 2)
        return root

    @staticmethod
    def _dates(path: str, fields: dict, nodes: dict[str, Node], warnings: list[Diagnostic]) -> None:
        note_type = fields.get("type")
        names = ["created", "updated", "archived_on"]
        if isinstance(note_type, str) and note_type in _EXTRA_DATES:
            names.append(_EXTRA_DATES[note_type])
        for name in names:
            if name not in nodes or fields[name] is None:
                continue
            node = nodes[name]
            if not isinstance(node, ScalarNode) or node.style not in {None, "", "'", '"'} or not _DATE.fullmatch(node.value):
                raise InvalidFrontmatter("invalid_date", "Expected a calendar date in YYYY-MM-DD form", _line(node), name)
            try:
                fields[name] = date.fromisoformat(node.value)
            except ValueError:
                raise InvalidFrontmatter("invalid_date", "Invalid calendar date", _line(node), name) from None
            if node.style in {None, ""}:
                warnings.append(Diagnostic(
                    "noncanonical_date", Severity.WARNING, path, "Quote dates in canonical YAML", name, _line(node),
                ))

    def decode(self, path: str, raw: bytes) -> NoteSnapshot:
        revision = sha256(raw).hexdigest()
        parts: _DocumentParts | None = None
        hint = None
        diagnostics: list[Diagnostic] = []
        try:
            try:
                parts = _split(raw.decode("utf-8-sig"))
            except UnicodeDecodeError:
                raise InvalidFrontmatter("invalid_encoding", "Expected a UTF-8 Markdown file") from None
            if parts.header is None:
                diagnostics.append(Diagnostic("legacy_note", Severity.WARNING, path, "No YAML frontmatter"))
                return NoteSnapshot(path, revision, NoteState.LEGACY, parts.body, diagnostics=tuple(diagnostics))
            root = self._mapping(parts.header)
            hint = _id_hint(root)
            _check_nodes(root)
            nodes = {key.value: value for key, value in root.value}
            fields = _new_yaml().load(parts.header)
            _check_finite(fields)
            if "schema_version" not in fields:
                diagnostics.append(Diagnostic("legacy_note", Severity.WARNING, path, "YAML has no schema version", "schema_version"))
                return NoteSnapshot(path, revision, NoteState.LEGACY, parts.body, parts.body_start_line,
                                    id_hint=hint, diagnostics=tuple(diagnostics))
            version = fields["schema_version"]
            if not isinstance(version, str) or not version.strip():
                raise InvalidFrontmatter("invalid_schema_version", "Schema version must be a non-empty string",
                                         _line(nodes["schema_version"]), "schema_version")
            if version != "1.0":
                diagnostics.append(Diagnostic("unsupported_version", Severity.ERROR, path, "Unsupported schema version",
                                              "schema_version", _line(nodes["schema_version"])))
                return NoteSnapshot(path, revision, NoteState.UNSUPPORTED_VERSION, parts.body, parts.body_start_line,
                                    id_hint=hint, diagnostics=tuple(diagnostics))
            self._dates(path, fields, nodes, diagnostics)
            try:
                metadata = _ADAPTER.validate_python(fields)
            except ValidationError as error:
                for issue in error.errors(include_input=False, include_url=False):
                    location = issue["loc"]
                    if location and location[0] in STATUSES:
                        location = location[1:]
                    error_type = issue["type"]
                    if error_type in {"union_tag_invalid", "union_tag_not_found"}:
                        location = ("type",)
                    field = None
                    line = 2
                    if location and location[0] in _SCHEMA_FIELDS:
                        name, *nested = location
                        indices = (str(part) for part in nested if type(part) is int)
                        field = ".".join((name, *indices))
                        if node := nodes.get(name):
                            line = _line(node)
                    message = _VALIDATION_MESSAGES.get(error_type, "Value violates the metadata schema")
                    diagnostics.append(Diagnostic("invalid_metadata", Severity.ERROR, path, message, field, line))
            else:
                state = NoteState.ARCHIVED if metadata.status == "archived" else (
                    NoteState.REGISTERED if metadata.id else NoteState.DRAFT
                )
                return NoteSnapshot(path, revision, state, parts.body, parts.body_start_line,
                                    metadata, hint, tuple(diagnostics))
        except InvalidFrontmatter as error:
            diagnostics.append(Diagnostic(error.code, Severity.ERROR, path, str(error), error.field, error.line))
        except YAMLError as error:
            mark = getattr(error, "problem_mark", None)
            diagnostics.append(Diagnostic("yaml_syntax", Severity.ERROR, path, "Malformed YAML frontmatter",
                                          line=mark.line + 2 if mark is not None else 2))
        except (ValueError, OverflowError, IndexError, TypeError):
            diagnostics.append(Diagnostic("yaml_value", Severity.ERROR, path, "YAML value could not be decoded", line=2))
        return NoteSnapshot(path, revision, NoteState.INVALID, parts.body if parts else None,
                            parts.body_start_line if parts else 1, id_hint=hint, diagnostics=tuple(diagnostics))
