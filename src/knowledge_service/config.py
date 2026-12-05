from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True, slots=True)
class VaultConfig:
    knowledge_root: Path
    obsidian_root: Path
    max_document_bytes: int = 8 * 1024 * 1024
    max_depth: int = 32

    def __post_init__(self) -> None:
        knowledge = Path(os.path.abspath(self.knowledge_root.expanduser()))
        obsidian = Path(os.path.abspath(self.obsidian_root.expanduser()))
        if not knowledge.is_relative_to(obsidian):
            raise ValueError("The Knowledge Vault must be inside the Obsidian root or share its root")
        if knowledge == Path("/") or not 1 <= self.max_depth <= 64 or self.max_document_bytes < 1:
            raise ValueError("Invalid vault root or read limits")
        object.__setattr__(self, "knowledge_root", knowledge)
        object.__setattr__(self, "obsidian_root", obsidian)

    @property
    def obsidian_prefix(self) -> tuple[str, ...]:
        return self.knowledge_root.relative_to(self.obsidian_root).parts
