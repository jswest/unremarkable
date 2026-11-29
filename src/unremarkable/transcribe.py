"""Turn pen strokes into text with a local Ollama model, and place it in the Markdown after its paragraph.

Each placed piece is a block: a blank line, then one line ending in ` ^ink-<id>`. A block is
the only thing added to the Markdown, so strip_ink_blocks gives back exactly the note the notebook knows.
"""

import hashlib
import io
import json
import re
import urllib.request
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

import ollama
from PIL import Image

from unremarkable.ink import InkGroup, render_strokes
from unremarkable.notebook import code_blocks, frontmatter_length
from unremarkable.vault import GENERATED_FOLDER

PROMPT = (
    "Transcribe the handwriting in this image exactly as written. "
    "Never correct spelling, grammar or numbers, and never guess: "
    "write [illegible] for anything you cannot read with confidence. "
    "Reply with the transcription only."
)

OLLAMA_URL = "http://localhost:11434"
INK_ID = re.compile(r" \^(ink-[0-9a-f]+)\s*$")


@dataclass(frozen=True)
class InkRecord:
    """What was last written for one block; the engine stores these, keyed by block ID."""

    tool: str
    text: str


@dataclass
class InkPlacement:
    markdown: str
    records: dict[str, InkRecord]
    conflicts: list[str]  # IDs of blocks corrected by hand whose strokes then changed; kept beside the new ones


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
    block_id: str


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
    return re.sub(r"\s*\n\s*", "<br>", response.message.content.strip())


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
    ink's line; ink beside the frontmatter, a table or a code block goes after it. Ink with no paragraph leaves
    its block where it is, or puts a new one at the end.
    """
    modes = {"pen": pen_mode, "pencil": pencil_mode}
    plain_lines, blocks_after = _split_blocks(markdown)
    last_lines = _last_lines(plain_lines)
    groups_by_slot: dict[tuple[int, int | None, str], list[InkGroup]] = {}
    for page_index, groups in enumerate(groups_by_page):
        for group in groups:
            if modes.get(group.tool, "ignore") != "ignore":
                groups_by_slot.setdefault((page_index, group.paragraph_index, group.tool), []).append(group)
    slots = [
        _Slot(tool, last_lines.get(line_index, line_index), slot_groups, _block_id(slot_groups))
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
            records[slot.block_id] = InkRecord(slot.tool, text)

        for block in outdated:
            if block.text == records[block.id].text:
                blocks.remove(block)
                del records[block.id]
            else:
                conflicts.append(block.id)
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


def _last_lines(lines: list[str]) -> dict[int, int]:
    """Where an ink block beside each line must go to not break the frontmatter, table or code block it is in.

    A block just above a table would break it too, being part of the same paragraph.
    """
    is_row = [line.lstrip().startswith("|") for line in lines] + [False]
    last_lines = {}
    for line_index in reversed(range(len(lines))):
        if is_row[line_index + 1]:
            last_lines[line_index] = last_lines[line_index + 1]
        elif is_row[line_index]:
            last_lines[line_index] = line_index
    for literal_lines in (range(frontmatter_length(lines)), *code_blocks(lines)):
        last_lines.update(dict.fromkeys(literal_lines, literal_lines.stop - 1))
    return last_lines


def _block_id(groups: list[InkGroup]) -> str:
    digest = hashlib.sha256()
    for group in groups:
        for line in group.lines:
            digest.update(repr([(round(point.x, 1), round(point.y, 1)) for point in line.points]).encode())
    return f"ink-{digest.hexdigest()[:8]}"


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
    plain_lines: list[str] = []
    blocks_after: dict[int, list[_Block]] = {}
    for index, line in enumerate(lines):
        ink_id = INK_ID.search(line)
        if not ink_id:
            plain_lines.append(line)
            continue
        if index > 0 and lines[index - 1] == "":
            plain_lines.pop()
        block = _Block(ink_id[1], line[: ink_id.start()])
        blocks_after.setdefault(max(len(plain_lines) - 1, 0), []).append(block)
    return plain_lines or [""], blocks_after


def _join_blocks(plain_lines: list[str], blocks_after: dict[int, list[_Block]]) -> str:
    lines = []
    for index, line in enumerate(plain_lines):
        lines.append(line)
        for block in blocks_after.get(index, []):
            lines += ["", f"{block.text} ^{block.id}"]
    return "\n".join(lines)
