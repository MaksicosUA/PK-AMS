from pathlib import Path


def note(
    *, kind: str = "idea", status: str = "new", note_id: str = '""',
    title: str = "Synthetic note", extra: str = "", body: str = "# Synthetic note\n",
) -> bytes:
    return (
        '---\nschema_version: "1.0"\n'
        f'id: {note_id}\ntype: {kind}\ntitle: "{title}"\nstatus: {status}\n'
        'created: "2026-01-01"\nupdated: "2026-01-02"\nauthor: ""\n'
        f"projects: []\nrelated: []\ntags: []\n{extra}---\n{body}"
    ).encode()


def put(root: Path, path: str, data: bytes) -> Path:
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    return destination
