"""What the last sync left on each side, kept on the tablet so any computer can sync next."""

import json
from dataclasses import asdict, dataclass, field

from unremarkable.transcribe import InkRecord


@dataclass
class NoteRecord:
    document_id: str
    modified: int  # the tablet's, as listed at the last sync
    markdown: str  # the vault's file, ink blocks included
    tablet_text: str  # the notebook's text as Markdown
    ink: dict[str, InkRecord] = field(default_factory=dict)


@dataclass
class PdfRecord:
    document_id: str
    modified: int
    content_hash: str  # the vault's file
    annotations_hash: str
    copy_stem: str  # names the annotated copy


@dataclass
class VaultState:
    """Records are keyed by path in the vault."""

    notes: dict[str, NoteRecord] = field(default_factory=dict)
    pdfs: dict[str, PdfRecord] = field(default_factory=dict)
    set_aside: list[str] = field(default_factory=list)  # documents in the vault's tablet folder that never sync


State = dict[str, VaultState]  # keyed by the vault's tablet folder


def dump_state(state: State) -> bytes:
    return json.dumps({folder: asdict(vault_state) for folder, vault_state in state.items()}, indent=1).encode()


def load_state(state: bytes) -> State:
    return {folder: _load_vault_state(raw) for folder, raw in json.loads(state).items()}


def _load_vault_state(raw: dict) -> VaultState:
    notes = {}
    for path, note in raw["notes"].items():
        ink = {block_id: InkRecord(**record) for block_id, record in note.pop("ink").items()}
        notes[path] = NoteRecord(**note, ink=ink)
    pdfs = {path: PdfRecord(**pdf) for path, pdf in raw["pdfs"].items()}
    return VaultState(notes, pdfs, raw["set_aside"])
