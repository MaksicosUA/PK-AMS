from io import StringIO
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .yaml_codec import _EXTRA_DATES, _split


_BOM = b"\xef\xbb\xbf"


def _yaml() -> YAML:
    writer = YAML(typ="rt", pure=True)
    writer.preserve_quotes = True
    writer.allow_duplicate_keys = False
    writer.allow_unicode = True
    return writer


def _date_fields(kind: str) -> tuple[str, ...]:
    return ("created", "updated", *([_EXTRA_DATES[kind]] if kind in _EXTRA_DATES else []))


def _quotes(fields: dict[str, Any], metadata: dict[str, Any]) -> None:
    for name in _date_fields(metadata["type"]):
        date = metadata.get(name)
        if isinstance(date, str):
            fields[name] = DoubleQuotedScalarString(date)


def _render(writer: YAML, fields: dict[str, Any], body: str, newline: str, bom: bytes) -> bytes:
    stream = StringIO()
    writer.dump(fields, stream)
    header = stream.getvalue().replace("\n", newline)
    return bom + f"---{newline}{header}---{newline}{body}".encode("utf-8")


def create_document(metadata: dict[str, Any], body: str) -> bytes:
    fields = dict(metadata)
    fields["schema_version"] = DoubleQuotedScalarString(metadata["schema_version"])
    _quotes(fields, metadata)
    return _render(_yaml(), fields, body, "\n", b"")


def revise_document(
    original: bytes, metadata: dict[str, Any], updates: dict[str, Any], body: str,
    *, remove: frozenset[str] = frozenset(),
) -> bytes:
    parts = _split(original.decode("utf-8-sig"))
    newline = "\r\n" if original.removeprefix(_BOM).startswith(b"---\r\n") else "\n"
    if not updates and not remove:
        body_length = len(parts.body.encode("utf-8"))
        header = original[:len(original) - body_length]
        if body and not header.endswith(b"\n"):
            header += newline.encode()
        return header + body.encode("utf-8")
    writer = _yaml()
    fields = writer.load(parts.header)
    for name in fields.keys() & remove:
        del fields[name]
    for name, value in updates.items():
        fields[name] = value
    _quotes(fields, metadata)
    return _render(writer, fields, body, newline, _BOM if original.startswith(_BOM) else b"")
