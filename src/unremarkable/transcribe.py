"""Turn pen strokes into text with a local Ollama model, and place it in the Markdown after its paragraph.

Each placed piece is a block: a blank line, then the text ending in ` ^ink-<id>`. A block is
the only thing added to the Markdown, so strip_ink_blocks gives back exactly the note the notebook knows.
"""

import hashlib
import io
import json
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import ollama
from PIL import Image

from unremarkable.ink import InkGroup, render_strokes
from unremarkable.vault import GENERATED_FOLDER

PROMPT = (
    "Transcribe the handwriting in this image exactly as written. "
    "Never correct spelling, grammar or numbers, and never guess: "
    "write [illegible] for anything you cannot read with confidence. "
    "Reply with the transcription only."
)

OLLAMA_URL = "http://localhost:11434"
INK_ID = re.compile(r" \^(ink-[0-9a-f]+)$")


@dataclass(frozen=True)
class InkRecord:
    """What was last written for one block; the engine stores these, keyed by block ID."""

    tool: str
    strokes_hash: str
    text: str


@dataclass
class InkConflict:
    """Strokes changed after a hand correction: the corrected block stays, beside the new transcription."""

    corrected_block_id: str
    corrected_text: str
    new_block_id: str
    new_text: str


@dataclass
class InkPlacement:
    markdown: str
    records: dict[str, InkRecord]
    conflicts: list[InkConflict] = field(default_factory=list)


@dataclass
class _Block:
    id: str
    text: str


def transcribe_image(image: Image.Image, model: str) -> str:
    _refuse_cloud_model(model)
    png = io.BytesIO()
    image.save(png, format="PNG")
    response = ollama.Client(host=OLLAMA_URL).chat(
        model=model,
        messages=[{"role": "user", "content": PROMPT, "images": [png.getvalue()]}],
        options={"temperature": 0},
        think=False,
    )
    # Blank lines would end the block early
    return re.sub(r"\n\s*\n", "\n", response.message.content.strip())


def place_ink(
    markdown: str,
    groups: list[InkGroup],
    pen_mode: str,
    pencil_mode: str,
    model: str,
    records: dict[str, InkRecord],
    vault_path: Path,
) -> InkPlacement:
    """Add a block after each paragraph that has pen or pencil ink, per the modes (text, image or ignore)."""
    modes = {"pen": pen_mode, "pencil": pencil_mode}
    plain_lines, blocks_after = _split_blocks(markdown)
    # rmscene's paragraph count skips an empty first paragraph, so it is one behind the line index
    line_offset = 1 if plain_lines[0] == "" else 0
    slots: dict[tuple[int, str], list[InkGroup]] = {}
    for group in groups:
        if modes.get(group.tool, "ignore") != "ignore":
            line_index = len(plain_lines) - 1 if group.paragraph_index is None else group.paragraph_index + line_offset
            slots.setdefault((line_index, group.tool), []).append(group)

    records = dict(records)
    conflicts = []
    for (line_index, tool), slot_groups in slots.items():
        blocks = blocks_after.setdefault(line_index, [])
        strokes_hash = _strokes_hash(slot_groups)
        block_id = f"ink-{strokes_hash[:8]}"
        current = next((block for block in blocks if block.id == block_id), None)
        if current is None:
            if modes[tool] == "image":
                image_path = vault_path / GENERATED_FOLDER / f"{block_id}.png"
                image_path.parent.mkdir(exist_ok=True)
                render_strokes(slot_groups).save(image_path)
                text = f"![[{GENERATED_FOLDER}/{block_id}.png]]"
            else:
                text = transcribe_image(render_strokes(slot_groups), model)
            current = _Block(block_id, text)
            blocks.append(current)
            records[block_id] = InkRecord(tool, strokes_hash, text)

        outdated = [b for b in blocks if b.id != block_id and b.id in records and records[b.id].tool == tool]
        for block in outdated:
            if block.text == records[block.id].text:
                blocks.remove(block)
                del records[block.id]
            else:
                conflicts.append(InkConflict(block.id, block.text, current.id, current.text))
    return InkPlacement(_join_blocks(plain_lines, blocks_after), records, conflicts)


def strip_ink_blocks(markdown: str) -> str:
    return "\n".join(_split_blocks(markdown)[0])


def _refuse_cloud_model(model: str) -> None:
    if model.endswith(("-cloud", ":cloud")) or _show_model(model).get("remote_host"):
        raise ValueError(f"{model} is hosted in the cloud; unremarkable only uses local Ollama models")


def _show_model(model: str) -> dict:
    # The ollama package's ShowResponse drops remote_host, so ask the API directly
    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/show", json.dumps({"model": model}).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request) as response:
        return json.load(response)


def _strokes_hash(groups: list[InkGroup]) -> str:
    digest = hashlib.sha256()
    for group in groups:
        for line in group.lines:
            digest.update(repr([(round(point.x, 1), round(point.y, 1)) for point in line.points]).encode())
    return digest.hexdigest()


def _split_blocks(markdown: str) -> tuple[list[str], dict[int, list[_Block]]]:
    """The Markdown without its blocks, and the blocks keyed by the index of the line they follow."""
    lines = markdown.split("\n")
    plain_lines: list[str] = []
    blocks_after: dict[int, list[_Block]] = {}
    index = 0
    while index < len(lines):
        end = _block_end(lines, index)
        if end is None:
            plain_lines.append(lines[index])
            index += 1
            continue
        last_line = lines[end - 1]
        text = "\n".join([*lines[index + 1 : end - 1], INK_ID.sub("", last_line)])
        blocks_after.setdefault(len(plain_lines) - 1, []).append(_Block(INK_ID.search(last_line)[1], text))
        index = end
    return plain_lines, blocks_after


def _block_end(lines: list[str], start: int) -> int | None:
    """The line after the block whose leading blank line is at start, or None if no block starts there."""
    if lines[start] != "":
        return None
    for index in range(start + 1, len(lines)):
        if lines[index] == "":
            return None
        if INK_ID.search(lines[index]):
            return index + 1
    return None


def _join_blocks(plain_lines: list[str], blocks_after: dict[int, list[_Block]]) -> str:
    lines = []
    for index, line in enumerate(plain_lines):
        lines.append(line)
        for block in blocks_after.get(index, []):
            lines += ["", f"{block.text} ^{block.id}"]
    return "\n".join(lines)
