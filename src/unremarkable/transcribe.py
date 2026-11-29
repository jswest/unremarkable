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
from difflib import SequenceMatcher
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


@dataclass
class _Slot:
    """The ink of one tool beside one paragraph, which gets one block."""

    tool: str
    line_index: int | None
    groups: list[InkGroup]
    strokes_hash: str

    @property
    def block_id(self) -> str:
        return f"ink-{self.strokes_hash[:8]}"


def transcribe_image(image: Image.Image, model: str) -> str:
    _refuse_cloud_model(model)
    png = io.BytesIO()
    image.save(png, format="PNG")
    response = ollama.Client(host=OLLAMA_URL, trust_env=False).chat(
        model=model,
        messages=[{"role": "user", "content": PROMPT, "images": [png.getvalue()]}],
        options={"temperature": 0},
        think=False,
    )
    # Blank lines would end the block early
    return re.sub(r"\n\s*\n", "\n", response.message.content.strip())


def place_ink(
    markdown: str,
    groups_by_page: list[list[InkGroup]],
    pen_mode: str,
    pencil_mode: str,
    model: str,
    records: dict[str, InkRecord],
    vault_path: Path,
) -> InkPlacement:
    """Put a block after each paragraph that has pen or pencil ink, per the modes (text, image or ignore).

    A group's paragraph_index is a line of the Markdown without its blocks. Known blocks move to their
    ink's line; ink with no paragraph leaves its block where it is, or puts a new one at the end.
    """
    modes = {"pen": pen_mode, "pencil": pencil_mode}
    plain_lines, blocks_after = _split_blocks(markdown)
    groups_by_slot: dict[tuple[int, int | None, str], list[InkGroup]] = {}
    for page_index, groups in enumerate(groups_by_page):
        for group in groups:
            if modes.get(group.tool, "ignore") != "ignore":
                groups_by_slot.setdefault((page_index, group.paragraph_index, group.tool), []).append(group)
    slots = [
        _Slot(tool, line_index, slot_groups, _strokes_hash(slot_groups))
        for (_, line_index, tool), slot_groups in groups_by_slot.items()
    ]
    current_ids = {slot.block_id for slot in slots}

    records = dict(records)
    conflicts = []
    for slot in slots:
        current = _take_block(slot, blocks_after, last_line=len(plain_lines) - 1)
        blocks = blocks_after.setdefault(slot.line_index, [])
        outdated = [
            block
            for block in blocks
            if block.id not in current_ids and block.id in records and records[block.id].tool == slot.tool
        ]
        if current is None:
            if modes[slot.tool] == "image":
                image_path = vault_path / GENERATED_FOLDER / f"{slot.block_id}.png"
                image_path.parent.mkdir(exist_ok=True)
                render_strokes(slot.groups).save(image_path)
                text = f"![[{GENERATED_FOLDER}/{slot.block_id}.png]]"
            else:
                text = transcribe_image(render_strokes(slot.groups), model)
            current = _Block(slot.block_id, text)
            blocks.insert(blocks.index(outdated[-1]) + 1 if outdated else len(blocks), current)
            records[slot.block_id] = InkRecord(slot.tool, slot.strokes_hash, text)

        for block in outdated:
            if block.text == records[block.id].text:
                blocks.remove(block)
                del records[block.id]
            else:
                conflicts.append(InkConflict(block.id, block.text, current.id, current.text))
    return InkPlacement(_join_blocks(plain_lines, blocks_after), records, conflicts)


def strip_ink_blocks(markdown: str) -> str:
    return "\n".join(_split_blocks(markdown)[0])


def carry_ink_blocks(markdown: str, new_plain_markdown: str) -> str:
    """The new Markdown, which has no blocks, with the old Markdown's blocks after the lines they followed."""
    old_lines, blocks_after = _split_blocks(markdown)
    new_lines = new_plain_markdown.split("\n")
    carried: dict[int, list[_Block]] = {}
    for _, old_start, old_end, start, end in SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        for old_index in range(old_start, old_end):
            new_index = max(min(start + old_index - old_start, end - 1), 0)
            carried.setdefault(new_index, []).extend(blocks_after.get(old_index, []))
    return _join_blocks(new_lines, carried)


def _refuse_cloud_model(model: str) -> None:
    if model.endswith(("-cloud", ":cloud")) or _show_model(model).get("remote_host"):
        raise ValueError(f"{model} is hosted in the cloud; unremarkable only uses local Ollama models")


def _show_model(model: str) -> dict:
    # The ollama package's ShowResponse drops remote_host, so ask the API directly
    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/show", json.dumps({"model": model}).encode(), {"Content-Type": "application/json"}
    )
    without_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with without_proxy.open(request) as response:
        return json.load(response)


def _strokes_hash(groups: list[InkGroup]) -> str:
    digest = hashlib.sha256()
    for group in groups:
        for line in group.lines:
            digest.update(repr([(round(point.x, 1), round(point.y, 1)) for point in line.points]).encode())
    return digest.hexdigest()


def _take_block(slot: _Slot, blocks_after: dict[int, list[_Block]], last_line: int) -> _Block | None:
    """Move the slot's block, if there is one, to the slot's line; a slot with no line takes its block's."""
    for line_index, blocks in blocks_after.items():
        for block in blocks:
            if block.id == slot.block_id:
                if slot.line_index is None:
                    slot.line_index = line_index
                elif slot.line_index != line_index:
                    blocks.remove(block)
                    blocks_after.setdefault(slot.line_index, []).append(block)
                return block
    if slot.line_index is None:
        slot.line_index = last_line
    return None


def _split_blocks(markdown: str) -> tuple[list[str], dict[int, list[_Block]]]:
    """The Markdown without its blocks, and the blocks keyed by the index of the line they follow."""
    lines = markdown.split("\n")
    if not markdown.startswith("\n\n"):
        # A note of handwriting alone starts with a block after one empty line; blank lines there are easily deleted.
        lines_without_blanks = markdown.lstrip("\n").split("\n")
        if _block_end(["", *lines_without_blanks], 0):
            lines = ["", "", *lines_without_blanks]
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
