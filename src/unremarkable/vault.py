import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import pathspec
import yaml

SYNCED_SUFFIXES = {".md", ".pdf"}
GENERATED_FOLDER = "_unremarkable"
IGNORE_FILE = ".unremarked"


@dataclass
class VaultFile:
    relative_path: Path
    kind: str
    content_hash: str
    pen_mode: str
    pencil_mode: str


def scan_vault(vault_path: Path, pen_mode: str, pencil_mode: str) -> list[VaultFile]:
    ignore_file = vault_path / IGNORE_FILE
    ignored = pathspec.PathSpec.from_lines(
        "gitwildmatch", ignore_file.read_text().splitlines() if ignore_file.exists() else []
    )

    vault_files = []
    for folder, subfolders, filenames in os.walk(vault_path):
        subfolders[:] = sorted(
            name for name in subfolders if not name.startswith(".") and name != GENERATED_FOLDER
        )
        for filename in sorted(filenames):
            relative_path = (Path(folder) / filename).relative_to(vault_path)
            if relative_path.suffix not in SYNCED_SUFFIXES or ignored.match_file(relative_path):
                continue
            content = (vault_path / relative_path).read_bytes()
            file_pen_mode, file_pencil_mode = pen_mode, pencil_mode
            if relative_path.suffix == ".md":
                overrides = read_overrides(content.decode())
                file_pen_mode = overrides.get("pen", pen_mode)
                file_pencil_mode = overrides.get("pencil", pencil_mode)
            vault_files.append(
                VaultFile(
                    relative_path=relative_path,
                    kind=relative_path.suffix,
                    content_hash=hashlib.sha256(content).hexdigest(),
                    pen_mode=file_pen_mode,
                    pencil_mode=file_pencil_mode,
                )
            )
    return vault_files


def read_overrides(markdown: str) -> dict:
    if not markdown.startswith("---\n"):
        return {}
    frontmatter, closed, _ = markdown[4:].partition("\n---")
    if not closed:
        return {}
    try:
        return (yaml.safe_load(frontmatter) or {}).get("unremarkable") or {}
    except yaml.YAMLError:
        # Obsidian users write frontmatter like `title: foo: bar`; sync with defaults
        return {}
