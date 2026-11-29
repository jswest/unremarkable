"""Convert between Markdown and the typed text of a reMarkable notebook.

A Markdown line and a notebook paragraph correspond one to one.
"""

import json
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from graphlib import TopologicalSorter
from io import BytesIO
from itertools import count, groupby, takewhile
from typing import NamedTuple
from uuid import UUID, uuid4

from rmscene import (
    CrdtId,
    CrdtSequence,
    CrdtSequenceItem,
    LwwValue,
    PageInfoBlock,
    RootTextBlock,
    SceneInfo,
    read_blocks,
    simple_text_document,
    write_blocks,
)
from rmscene.scene_items import END_MARKER, ParagraphStyle, Text
from rmscene.text import expand_text_items

PAGE_WIDTH = 1620
PAGE_HEIGHT = 2160
TEXT_WIDTH = 1152
TEXT_TOP = 234

BOLD_ON, BOLD_OFF, ITALIC_ON, ITALIC_OFF = 1, 2, 3, 4

DEFAULT_MARKERS = {
    ParagraphStyle.PLAIN: "",
    ParagraphStyle.HEADING: "# ",
    ParagraphStyle.BULLET: "- ",
    ParagraphStyle.BULLET2: "\t- ",
    ParagraphStyle.CHECKBOX: "- [ ] ",
    ParagraphStyle.CHECKBOX_CHECKED: "- [x] ",
}

# Tried in order, so a checkbox is recognised before the bullet it starts with.
MARKER_PATTERNS = [
    (ParagraphStyle.HEADING, re.compile(r"# +")),
    (ParagraphStyle.CHECKBOX, re.compile(r"[-*+] \[ \] ")),
    (ParagraphStyle.CHECKBOX_CHECKED, re.compile(r"[-*+] \[[xX]\] ")),
    (ParagraphStyle.BULLET, re.compile(r"[-*+] +")),
    (ParagraphStyle.BULLET2, re.compile(r"(?:\t| {2,4})[-*+] +(?!\[[ xX]\] )")),
]

# Numbered lists, quotes and callouts, tables, deeper headings, indented code.
LITERAL_LINE = re.compile(r"\s*(?:\d+[.)]\s|>|\||#{2,6}\s)|\t| {4}")
CODE_FENCE = re.compile(r" {0,3}(`{3,}(?!.*`)|~{3,})")

INLINE_MARKUP = re.compile(
    r"""
    (?P<literal>
        \\.
      | (?P<backticks>`+)(?!`).+?(?<!`)(?P=backticks)(?!`)
      | !?\[\[.+?\]\]
      | !?\[[^\]]*\]\([^)]*\)
      | https?://\S+
    )
  | \*\*(?=\S)(?P<bold>.+?)(?<=\S)\*\*(?!\*)
  | (?<!\w)__(?=\S)(?P<bold_underscored>.+?)(?<=\S)__(?!\w)
  | \*(?![\s*])(?P<italic>(?:[^*]|\*\*[^*]+\*\*)+)(?<!\s)\*(?!\*)
  | (?<!\w)_(?![\s_])(?P<italic_underscored>(?:[^_]|__[^_]+__)+)(?<!\s)_(?!\w)
    """,
    re.VERBOSE,
)


class Format(NamedTuple):
    bold: bool = False
    italic: bool = False


@dataclass(frozen=True)
class Span:
    text: str
    bold: bool = False
    italic: bool = False


@dataclass(frozen=True)
class Paragraph:
    style: ParagraphStyle
    spans: tuple[Span, ...]
    marker: str = field(default="", compare=False)

    @property
    def text(self) -> str:
        return "".join(span.text for span in self.spans)


def markdown_to_paragraphs(markdown: str) -> list[Paragraph]:
    lines = markdown.split("\n")
    literal_lines = set(range(frontmatter_length(lines))).union(*code_blocks(lines))
    return [
        _literal_paragraph(line) if line_number in literal_lines else _parse_line(line)
        for line_number, line in enumerate(lines)
    ]


def paragraphs_to_markdown(paragraphs: list[Paragraph], previous_markdown: str = "") -> str:
    """Write paragraphs as Markdown, keeping the source of every line that still says the same."""
    previous_lines = previous_markdown.split("\n")
    previous_paragraphs = markdown_to_paragraphs(previous_markdown)
    source_of = dict(zip(previous_paragraphs, previous_lines))
    markers = dict(DEFAULT_MARKERS)
    lines = []
    matcher = SequenceMatcher(None, previous_paragraphs, paragraphs, autojunk=False)
    for tag, previous_start, previous_end, start, end in matcher.get_opcodes():
        for paragraph in previous_paragraphs[previous_start:previous_end]:
            markers[paragraph.style] = paragraph.marker
        if tag == "equal":
            lines += previous_lines[previous_start:previous_end]
        else:
            for paragraph in paragraphs[start:end]:
                rewritten = markers[paragraph.style] + _spans_to_markdown(paragraph.spans)
                lines.append(source_of.get(paragraph, rewritten))
    return "\n".join(lines)


def page_to_paragraphs(rm_page: bytes, highlights: Iterable[tuple[int, str]] = ()) -> list[Paragraph]:
    """Read a page's typed text, with each (paragraph_index, text) highlight marked as ==text==."""
    text = next((block.value for block in read_blocks(BytesIO(rm_page)) if isinstance(block, RootTextBlock)), None)
    if text is None:
        return []

    paragraphs = characters_to_paragraphs(list(characters_in_order(text)), text.styles)
    highlights_by_paragraph = {}
    for paragraph_index, highlighted in highlights:
        highlights_by_paragraph.setdefault(paragraph_index, []).append(highlighted)
    for index, highlighted_texts in highlights_by_paragraph.items():
        paragraphs[index] = _mark_highlights(paragraphs[index], highlighted_texts)
    return paragraphs


def create_notebook(markdown: str, visible_name: str, parent_id: str) -> tuple[str, dict[str, bytes]]:
    """Return a new notebook's UUID and its files, keyed by path relative to the xochitl directory."""
    document_id = str(uuid4())
    page_id = str(uuid4())
    author_id = uuid4()
    rm_page = _build_page(markdown_to_paragraphs(markdown), author_id)
    now = str(int(time.time() * 1000))

    content = {
        "cPages": {
            "lastOpened": {"timestamp": "0:0", "value": ""},
            "original": {"timestamp": "0:0", "value": -1},
            "pages": [
                {
                    "id": page_id,
                    "idx": {"timestamp": "1:2", "value": "ba"},
                    "modifed": now,
                    "template": {"timestamp": "1:1", "value": "Blank"},
                }
            ],
            "uuids": [{"first": str(author_id), "second": 1}],
        },
        "coverPageNumber": -1,
        "customZoomCenterX": 0,
        "customZoomCenterY": 936,
        "customZoomOrientation": "portrait",
        "customZoomPageHeight": 1872,
        "customZoomPageWidth": 1404,
        "customZoomScale": 1,
        "documentMetadata": {},
        "extraMetadata": {},
        "fileType": "notebook",
        "fontName": "",
        "formatVersion": 2,
        "lineHeight": 100,
        "orientation": "portrait",
        "pageCount": 1,
        "pageTags": [],
        "sizeInBytes": str(len(rm_page)),
        "tags": [],
        "textAlignment": "justify",
        "textScale": 1,
        "zoomMode": "bestFit",
    }
    metadata = {
        "createdTime": now,
        "lastModified": now,
        "lastOpened": "0",
        "lastOpenedPage": -1,
        "new": False,
        "parent": parent_id,
        "pinned": False,
        "source": "",
        "type": "DocumentType",
        "visibleName": visible_name,
    }
    return document_id, {
        f"{document_id}.content": json.dumps(content, indent=4).encode(),
        f"{document_id}.metadata": json.dumps(metadata, indent=4).encode(),
        f"{document_id}/{page_id}.rm": rm_page,
    }


def characters_in_order(text: Text) -> Iterator[CrdtSequenceItem[str | int]]:
    """Yield each character, format code and deleted character in document order.

    Iterating rmscene's CrdtSequence gives the same order but takes quadratic time.
    """
    characters = {character.item_id: character for character in expand_text_items(text.items.sequence_items())}
    sorter = TopologicalSorter()
    for character in characters.values():
        sorter.add(character.item_id)
        if character.left_id in characters:
            sorter.add(character.item_id, character.left_id)
        if character.right_id in characters:
            sorter.add(character.right_id, character.item_id)
    sorter.prepare()
    while sorter.is_active():
        ready_ids = sorter.get_ready()
        yield from (characters[item_id] for item_id in sorted(ready_ids))
        sorter.done(*ready_ids)


def characters_to_paragraphs(
    characters: list[CrdtSequenceItem[str | int]], styles: dict[CrdtId, LwwValue[ParagraphStyle]]
) -> list[Paragraph]:
    paragraph_ids = [END_MARKER]
    paragraph_spans = [[]]
    text_format = Format()
    for character in characters:
        if isinstance(character.value, int):
            text_format = apply_format_code(text_format, character.value)
        elif character.value == "\n":
            paragraph_ids.append(character.item_id)
            paragraph_spans.append([])
        else:
            paragraph_spans[-1].append(Span(character.value, *text_format))

    paragraphs = []
    for paragraph_id, spans in zip(paragraph_ids, paragraph_spans):
        style = styles[paragraph_id].value if paragraph_id in styles else ParagraphStyle.PLAIN
        if style == ParagraphStyle.BOLD:
            spans = [replace(span, bold=True) for span in spans]
        if style not in DEFAULT_MARKERS:
            style = ParagraphStyle.PLAIN
        paragraphs.append(Paragraph(style, _merge_spans(spans)))
    return paragraphs


def apply_format_code(text_format: Format, code: int) -> Format:
    changes = {
        BOLD_ON: {"bold": True},
        BOLD_OFF: {"bold": False},
        ITALIC_ON: {"italic": True},
        ITALIC_OFF: {"italic": False},
    }
    return text_format._replace(**changes.get(code, {}))


def format_spans(formats: list[Format]) -> Iterator[tuple[int, int, int]]:
    """Each stretch of bold or italic characters: its on code (the off code is one more), start and end."""
    for on_code, is_formatted in (
        (BOLD_ON, [text_format.bold for text_format in formats]),
        (ITALIC_ON, [text_format.italic for text_format in formats]),
    ):
        position = 0
        for formatted, run in groupby(is_formatted):
            start = position
            position += len(list(run))
            if formatted:
                yield on_code, start, position


def frontmatter_length(lines: list[str]) -> int:
    if lines[0] != "---" or "---" not in lines[1:]:
        return 0
    return lines.index("---", 1) + 1


def code_blocks(lines: list[str]) -> Iterator[range]:
    """The line numbers of each fenced code block, fences included."""
    start = None
    for line_number in range(frontmatter_length(lines), len(lines)):
        line = lines[line_number]
        fence = CODE_FENCE.match(line)
        if start is None and fence:
            start, open_fence = line_number, fence[1]
        elif start is not None and line.strip().startswith(open_fence) and not line.strip().strip(open_fence[0]):
            yield range(start, line_number + 1)
            start = None
    if start is not None:
        yield range(start, len(lines))


def _literal_paragraph(line: str) -> Paragraph:
    return Paragraph(ParagraphStyle.PLAIN, _merge_spans([Span(line)]))


def _parse_line(line: str) -> Paragraph:
    for style, pattern in MARKER_PATTERNS:
        if marker := pattern.match(line):
            return Paragraph(style, _parse_inline(line[marker.end() :]), marker[0])
    if LITERAL_LINE.match(line):
        return _literal_paragraph(line)
    return Paragraph(ParagraphStyle.PLAIN, _parse_inline(line))


def _parse_inline(markdown: str) -> tuple[Span, ...]:
    spans = []
    position = 0
    for match in INLINE_MARKUP.finditer(markdown):
        spans.append(Span(markdown[position : match.start()]))
        position = match.end()
        if bold := match["bold"] or match["bold_underscored"]:
            spans += [replace(span, bold=True) for span in _parse_inline(bold)]
        elif italic := match["italic"] or match["italic_underscored"]:
            spans += [replace(span, italic=True) for span in _parse_inline(italic)]
        else:
            spans.append(Span(match["literal"]))
    spans.append(Span(markdown[position:]))
    return _merge_spans(spans)


def _merge_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    with_text = [span for span in spans if span.text]
    return tuple(
        Span("".join(span.text for span in run), bold, italic)
        for (bold, italic), run in groupby(with_text, key=lambda span: (span.bold, span.italic))
    )


def _spans_to_markdown(spans: tuple[Span, ...]) -> str:
    if not spans:
        return ""
    bold_run = list(takewhile(lambda span: span.bold, spans))
    italic_run = list(takewhile(lambda span: span.italic, spans))
    if not bold_run and not italic_run:
        return spans[0].text + _spans_to_markdown(spans[1:])

    if len(bold_run) >= len(italic_run):
        delimiter, run = "**", [replace(span, bold=False) for span in bold_run]
    else:
        delimiter, run = "*", [replace(span, italic=False) for span in italic_run]
    inner = _spans_to_markdown(tuple(run))
    return _wrap_inside_whitespace(inner, delimiter) + _spans_to_markdown(spans[len(run) :])


def _wrap_inside_whitespace(markdown: str, delimiter: str) -> str:
    stripped = markdown.strip()
    if not stripped:
        return markdown
    before, after = markdown.split(stripped, 1)
    return before + delimiter + stripped + delimiter + after


def _mark_highlights(paragraph: Paragraph, highlighted_texts: list[str]) -> Paragraph:
    characters = [Span(character, span.bold, span.italic) for span in paragraph.spans for character in span.text]
    insertions = []
    # A highlight outlives words that were edited away in Obsidian.
    for highlighted in {text for text in highlighted_texts if text in paragraph.text}:
        start = paragraph.text.index(highlighted)
        end = start + len(highlighted)
        already_marked = paragraph.text[:start].endswith("==") and paragraph.text[end:].startswith("==")
        if not already_marked:
            surrounded = characters[max(start - 1, 0) : end + 1]
            mark = Span(
                "==",
                bold=all(character.bold for character in surrounded),
                italic=all(character.italic for character in surrounded),
            )
            insertions += [(start, mark), (end, mark)]
    for position, mark in sorted(insertions, key=lambda insertion: insertion[0], reverse=True):
        characters.insert(position, mark)
    return replace(paragraph, spans=_merge_spans(characters))


def _build_page(paragraphs: list[Paragraph], author_id: UUID) -> bytes:
    text = _build_text(paragraphs)
    plain_text = "\n".join(paragraph.text for paragraph in paragraphs)
    blocks = []
    # rmscene stores UUIDs little-endian but the tablet reads them in plain byte order.
    for block in simple_text_document(plain_text, author_uuid=UUID(bytes_le=author_id.bytes)):
        if isinstance(block, RootTextBlock):
            block.value = text
        blocks.append(block)
        if isinstance(block, PageInfoBlock):
            blocks.append(_scene_info())
    page = BytesIO()
    write_blocks(page, blocks)
    return page.getvalue()


def _scene_info() -> SceneInfo:
    # The page size is field 5: an eight-byte subblock rmscene 0.6 doesn't write itself.
    page_size_field = b"\x5c\x08\x00\x00\x00" + PAGE_WIDTH.to_bytes(4, "little") + PAGE_HEIGHT.to_bytes(4, "little")
    return SceneInfo(
        current_layer=LwwValue(END_MARKER, END_MARKER),
        background_visible=LwwValue(END_MARKER, True),
        root_document_visible=LwwValue(END_MARKER, True),
        extra_data=page_size_field,
    )


def _build_text(paragraphs: list[Paragraph]) -> Text:
    text = "\n".join(paragraph.text for paragraph in paragraphs)
    formats = []
    for paragraph in paragraphs:
        formats += [Format(span.bold, span.italic) for span in paragraph.spans for _ in span.text]
        formats.append(Format())  # the newline

    first_number = 16
    new_numbers = count(first_number + len(text))

    def character_id(position: int) -> CrdtId:
        return CrdtId(1, first_number + position) if 0 <= position < len(text) else END_MARKER

    # The tablet shows a span only if its codes are newer than the text, linked to the characters on both sides,
    # and numbered one after the other.
    codes = []
    for on_code, start, end in format_spans(formats):
        for position, code in ((start, on_code), (end, on_code + 1)):
            code_id = CrdtId(1, next(new_numbers))
            item = CrdtSequenceItem(code_id, character_id(position - 1), character_id(position), 0, code)
            codes.append((position, item))
    run_starts = sorted({0, *(position for position, _ in codes)} - {len(text)})
    runs = [
        (start, CrdtSequenceItem(character_id(start), character_id(start - 1), END_MARKER, 0, text[start:end]))
        for start, end in zip(run_starts, [*run_starts[1:], len(text)])
    ]
    items = [item for _, item in sorted(codes + runs, key=lambda positioned: positioned[0])]

    newline_ids = [character_id(position) for position, character in enumerate(text) if character == "\n"]
    styles = {
        paragraph_id: LwwValue(CrdtId(1, next(new_numbers)), paragraph.style)
        for paragraph_id, paragraph in zip([END_MARKER, *newline_ids], paragraphs)
    }
    return Text(CrdtSequence(items), styles, pos_x=-TEXT_WIDTH / 2, pos_y=TEXT_TOP, width=TEXT_WIDTH)
