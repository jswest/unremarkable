"""Change a notebook page's typed text in place, so ink stays with the characters it is anchored to."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from io import BytesIO
from itertools import count, groupby

from rmscene import (
    AuthorIdsBlock,
    Block,
    CrdtId,
    CrdtSequence,
    CrdtSequenceItem,
    DataStream,
    LwwValue,
    RootTextBlock,
    SceneLineItemBlock,
    TaggedBlockReader,
    TaggedBlockWriter,
    TreeNodeBlock,
)
from rmscene.scene_items import END_MARKER, ParagraphStyle
from rmscene.text import expand_text_item

from unremarkable.notebook import (
    Format,
    Paragraph,
    apply_format_code,
    characters_in_order,
    format_codes_between,
    markdown_to_paragraphs,
    page_to_paragraphs,
)


@dataclass(frozen=True)
class Character:
    """A visible character, a newline, or (without an item) one the page doesn't store: new text or a highlight's =="""

    value: str
    format: Format
    item: CrdtSequenceItem[str] | None = None


@dataclass(frozen=True)
class EditedPage:
    rm_page: bytes
    removes_inked_anchor: bool


class IdRecorder(DataStream):
    """Remembers the highest counter read, including in fields rmscene discards."""

    highest_counter = 0

    def read_crdt_id(self) -> CrdtId:
        crdt_id = super().read_crdt_id()
        self.highest_counter = max(self.highest_counter, crdt_id.part2)
        return crdt_id


def edit_page(rm_page: bytes, markdown: str, highlights: Iterable[tuple[int, str]] = ()) -> EditedPage:
    """Make a page's text say what the Markdown says, given the page's highlights as ink.read_page returns them.

    Every block but the text is copied byte for byte, because rmscene doesn't rewrite strokes faithfully.
    """
    shown_paragraphs = page_to_paragraphs(rm_page, highlights)
    wanted_paragraphs = markdown_to_paragraphs(markdown)
    if shown_paragraphs == wanted_paragraphs:
        return EditedPage(rm_page, removes_inked_anchor=False)

    recorder = IdRecorder(BytesIO(rm_page))
    blocks = []
    for block, span in _read_blocks(recorder):
        blocks.append(block)
        if isinstance(block, RootTextBlock):
            text_block, text_span = block, span
        elif isinstance(block, AuthorIdsBlock):
            author = min(block.author_uuids)
    text = text_block.value

    old_items = list(characters_in_order(text))
    highest_counter = max([recorder.highest_counter, *(item.item_id.part2 for item in old_items)])
    new_ids = (CrdtId(author, counter) for counter in count(highest_counter + 1))

    old_lines = _lines_of_characters(old_items, shown_paragraphs)
    old_styles = _styles_of_paragraphs(old_items, text.styles)
    wanted_characters, wanted_styles = _match_characters(shown_paragraphs, old_lines, old_styles, wanted_paragraphs)
    new_items = _merge(old_items, wanted_characters, new_ids)

    styles = dict(text.styles)
    for paragraph_id, style, wanted_style in zip(
        _paragraph_ids(new_items), _styles_of_paragraphs(new_items, styles), wanted_styles
    ):
        if style != wanted_style:
            styles[paragraph_id] = LwwValue(next(new_ids), wanted_style)

    text_block.value = replace(text, items=CrdtSequence(_pack(new_items, text.items.sequence_items())), styles=styles)
    text_bytes = BytesIO()
    text_block.write(TaggedBlockWriter(text_bytes))

    kept_ids = {character.item.item_id for character in wanted_characters if character.item}
    return EditedPage(
        rm_page[: text_span.start] + text_bytes.getvalue() + rm_page[text_span.stop :],
        _removes_inked_anchor(blocks, old_lines, kept_ids),
    )


def _read_blocks(data: DataStream) -> Iterator[tuple[Block, slice]]:
    reader = TaggedBlockReader(data.data)
    reader.data = data
    reader.read_header()
    start = data.tell()
    while block := Block.read(reader):
        yield block, slice(start, data.tell())
        start = data.tell()


def _lines_of_characters(
    items: list[CrdtSequenceItem[str | int]], shown_paragraphs: list[Paragraph]
) -> list[list[Character]]:
    """Each paragraph's characters and the newline that ends it, where shown paragraphs may add ==highlight== marks."""
    stored_lines = [[]]
    text_format = Format()
    for item in items:
        if isinstance(item.value, int):
            text_format = apply_format_code(text_format, item.value)
        elif item.value:
            stored_lines[-1].append(Character(item.value, text_format, item))
            if item.value == "\n":
                stored_lines.append([])

    lines = []
    for stored_line, paragraph in zip(stored_lines, shown_paragraphs):
        line = []
        for shown_value in paragraph.text:
            is_stored = stored_line and stored_line[0].value == shown_value
            line.append(stored_line.pop(0) if is_stored else Character(shown_value, Format()))
        lines.append(line + stored_line)
    return lines


def _paragraph_ids(items: list[CrdtSequenceItem[str | int]]) -> list[CrdtId]:
    return [END_MARKER] + [item.item_id for item in items if item.value == "\n"]


def _styles_of_paragraphs(
    items: list[CrdtSequenceItem[str | int]], styles: dict[CrdtId, LwwValue[ParagraphStyle]]
) -> list[ParagraphStyle]:
    return [
        styles[paragraph_id].value if paragraph_id in styles else ParagraphStyle.PLAIN
        for paragraph_id in _paragraph_ids(items)
    ]


def _match_characters(
    shown_paragraphs: list[Paragraph],
    old_lines: list[list[Character]],
    old_styles: list[ParagraphStyle],
    wanted_paragraphs: list[Paragraph],
) -> tuple[list[Character], list[ParagraphStyle]]:
    """The wanted characters, with the item of each one the page already has, and the wanted paragraph styles."""
    wanted_lines = [
        [Character(value, Format(span.bold, span.italic)) for span in paragraph.spans for value in span.text]
        + [Character("\n", Format())]
        for paragraph in wanted_paragraphs
    ]
    wanted_lines[-1].pop()

    characters = []
    styles = []
    matcher = SequenceMatcher(None, shown_paragraphs, wanted_paragraphs, autojunk=False)
    for tag, old_start, old_end, start, end in matcher.get_opcodes():
        old = [character for line in old_lines[old_start:old_end] for character in line]
        wanted = [character for line in wanted_lines[start:end] for character in line]
        if tag == "equal":
            styles += old_styles[old_start:old_end]
            matching_blocks = [(0, 0, min(len(old), len(wanted)))]
        else:
            styles += [paragraph.style for paragraph in wanted_paragraphs[start:end]]
            matching_blocks = SequenceMatcher(
                None, [character.value for character in old], [character.value for character in wanted], autojunk=False
            ).get_matching_blocks()

        for old_start_index, start_index, length in matching_blocks:
            for offset in range(length):
                match = old[old_start_index + offset]
                is_highlight_mark = match.item is None
                if is_highlight_mark:
                    wanted[start_index + offset] = None
                elif tag == "equal":
                    wanted[start_index + offset] = match
                else:
                    wanted[start_index + offset] = replace(wanted[start_index + offset], item=match.item)
        characters += [character for character in wanted if character]
    return characters, styles


def _merge(
    old_items: list[CrdtSequenceItem[str | int]], wanted_characters: list[Character], new_ids: Iterator[CrdtId]
) -> list[CrdtSequenceItem[str | int]]:
    """Insert what is wanted among the old items, and mark as deleted what isn't."""
    position_of = {item.item_id: position for position, item in enumerate(old_items)}
    merged = []
    position = 0
    text_format = Format()

    def insert(value: str | int) -> None:
        merged.append(CrdtSequenceItem(None, END_MARKER, END_MARKER, 0, value))

    def advance(next_position: int, wanted_format: Format) -> None:
        nonlocal position, text_format
        passed = old_items[position:next_position]
        position = next_position
        format_after_passed = text_format
        for item in passed:
            if isinstance(item.value, int):
                format_after_passed = apply_format_code(format_after_passed, item.value)
        # Nothing would order an old format code and new text in the same place.
        follows_new_text = bool(merged) and merged[-1].item_id is None
        keeps_format_codes = format_after_passed == wanted_format and not follows_new_text
        if keeps_format_codes:
            text_format = wanted_format
        for item in passed:
            is_kept = isinstance(item.value, int) and keeps_format_codes
            merged.append(item if is_kept else _deleted(item))

        for code in format_codes_between(text_format, wanted_format):
            insert(code)
        text_format = wanted_format

    for character in wanted_characters:
        if character.item:
            advance(position_of[character.item.item_id], character.format)
            merged.append(character.item)
            position += 1
        else:
            advance(position, character.format)
            insert(character.value)
    advance(len(old_items), Format())

    _link_inserted(merged, new_ids)
    return merged


def _link_inserted(items: list[CrdtSequenceItem[str | int]], new_ids: Iterator[CrdtId]) -> None:
    """Give the inserted items, which have no IDs yet, their IDs and neighbours.

    The tablet shows a format code only if it is newer than the characters on both sides and linked to them.
    So text is linked to text, and to deleted items and format codes only where other items already are.
    """
    linked_ids = {linked_id for item in items for linked_id in (item.left_id, item.right_id)}
    old_text_ids = {item.item_id for item in items if item.item_id and item.value and isinstance(item.value, str)}
    inserted = [item for item in items if item.item_id is None]
    text_before_codes = sorted(inserted, key=lambda item: isinstance(item.value, int))
    for item in text_before_codes:
        item.item_id = next(new_ids)

    new_text_ids = {item.item_id for item in inserted if isinstance(item.value, str)}
    new_code_ids = {item.item_id for item in inserted if isinstance(item.value, int)}
    text_ids = old_text_ids | new_text_ids
    _set_neighbours(items, new_text_ids, text_ids | linked_ids, old_text_ids | linked_ids)
    _set_neighbours(items, new_code_ids, text_ids, text_ids)


def _set_neighbours(
    items: list[CrdtSequenceItem[str | int]], ids: set[CrdtId], left_ids: set[CrdtId], right_ids: set[CrdtId]
) -> None:
    """Link the items with these IDs to the nearest items allowed on their left and on their right."""
    nearest_id = END_MARKER
    for item in items:
        if item.item_id in ids:
            item.left_id = nearest_id
        if item.item_id in left_ids:
            nearest_id = item.item_id
    nearest_id = END_MARKER
    for item in reversed(items):
        if item.item_id in ids:
            item.right_id = nearest_id
        if item.item_id in right_ids:
            nearest_id = item.item_id


def _deleted(item: CrdtSequenceItem[str | int]) -> CrdtSequenceItem[str]:
    return replace(item, deleted_length=1, value="")


def _pack(
    items: list[CrdtSequenceItem[str | int]], old_packed_items: list[CrdtSequenceItem[str | int]]
) -> list[CrdtSequenceItem[str | int]]:
    """Join single characters back into runs as the tablet does, splitting its own runs only where they changed."""
    old_run_of = {
        character.item_id: packed_item for packed_item in old_packed_items for character in expand_text_item(packed_item)
    }

    def run_key(item: CrdtSequenceItem[str | int]) -> tuple:
        old_run = old_run_of.get(item.item_id)
        format_code_id = item.item_id if isinstance(item.value, int) else None
        return old_run and old_run.item_id, bool(item.deleted_length), format_code_id

    packed = []
    for (old_run_id, is_deleted, format_code_id), run in groupby(items, key=run_key):
        run = list(run)
        first = run[0]
        packed.append(
            CrdtSequenceItem(
                first.item_id,
                first.left_id,
                old_run_of[old_run_id].right_id if old_run_id else first.right_id,
                len(run) if is_deleted else 0,
                first.value if format_code_id else "".join(item.value for item in run),
            )
        )
    return packed


def _removes_inked_anchor(blocks: list[Block], old_lines: list[list[Character]], kept_ids: set[CrdtId]) -> bool:
    """Whether ink loses its anchor, or the newline ending the anchor's paragraph."""
    inked_groups = {
        block.parent_id for block in blocks if isinstance(block, SceneLineItemBlock) and block.item.value is not None
    }
    anchor_ids = {
        block.group.anchor_id.value
        for block in blocks
        if isinstance(block, TreeNodeBlock) and block.group.node_id in inked_groups and block.group.anchor_id
    }
    for line in old_lines:
        stored = [character for character in line if character.item]
        anchors_in_line = anchor_ids.intersection(character.item.item_id for character in stored)
        newline_ids = {character.item.item_id for character in stored if character.value == "\n"}
        if anchors_in_line and not anchors_in_line | newline_ids <= kept_ids:
            return True
    return False
