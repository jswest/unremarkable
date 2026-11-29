"""Read a page's strokes, sort them by tool, and render them to PNG."""

from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw
from rmc.exporters.svg import TEXT_TOP_Y
from rmc.exporters.writing_tools import RM_PALETTE
from rmscene import SceneTree, read_tree
from rmscene.scene_items import END_MARKER, GlyphRange, Group, Line, ParagraphStyle, Pen, PenColor

from unremarkable.notebook import characters_in_order, characters_to_paragraphs

PAGE_WIDTH = 1620
PAGE_HEIGHT = 2160
DEFAULT_LINE_HEIGHT = 70
# rmc's table (made on a reMarkable 2) has 35 for list items; the Paper Pro's tablet render spaces them 70 apart
LINE_HEIGHTS = {ParagraphStyle.HEADING: 150}
CROP_PADDING = 24

PENCILS = {Pen.PENCIL_1, Pen.PENCIL_2, Pen.MECHANICAL_PENCIL_1, Pen.MECHANICAL_PENCIL_2}
HIGHLIGHTERS = {Pen.HIGHLIGHTER_1, Pen.HIGHLIGHTER_2}
ERASERS = {Pen.ERASER, Pen.ERASER_AREA}


@dataclass
class InkGroup:
    """Strokes of one tool that the tablet stored together."""

    tool: str  # "pen", "pencil" or "highlighter"
    paragraph_index: int | None  # None when the group is not anchored to text
    offset: tuple[float, float]  # page position the stroke coordinates are relative to
    lines: list[Line]


@dataclass
class Page:
    groups: list[InkGroup] = field(default_factory=list)
    highlights: list[tuple[int, str]] = field(default_factory=list)  # (paragraph_index, text)
    glyph_ranges: list[GlyphRange] = field(default_factory=list)


def tool_of(pen: Pen) -> str:
    if pen in PENCILS:
        return "pencil"
    if pen in HIGHLIGHTERS:
        return "highlighter"
    return "pen"


def read_page(rm_path: Path) -> Page:
    with open(rm_path, "rb") as rm_file:
        tree = read_tree(rm_file)
    paragraph_bottoms, paragraph_texts, paragraph_of_char = _layout_text(tree)
    page = Page()
    _collect(tree.root, (0.0, 0.0), paragraph_of_char, paragraph_bottoms, page)
    if paragraph_texts:  # highlights on a PDF page have no typed paragraph
        page.highlights = [
            (_paragraph_of_highlight(glyph_range, paragraph_texts, paragraph_bottoms), glyph_range.text)
            for glyph_range in page.glyph_ranges
        ]
    return page


def _layout_text(tree: SceneTree) -> tuple[list[float], list[str], dict]:
    """Estimate each paragraph's bottom y (which ink is drawn relative to), and map every character ID to its paragraph."""
    paragraph_bottoms: list[float] = []
    paragraph_texts: list[str] = []
    paragraph_of_char: dict = {}
    if tree.root_text is None:
        return paragraph_bottoms, paragraph_texts, paragraph_of_char
    bottom = tree.root_text.pos_y + TEXT_TOP_Y
    characters = list(characters_in_order(tree.root_text))
    for paragraph in characters_to_paragraphs(characters, tree.root_text.styles):
        bottom += LINE_HEIGHTS.get(paragraph.style, DEFAULT_LINE_HEIGHT)
        paragraph_bottoms.append(bottom)
        paragraph_texts.append(paragraph.text)
    paragraph_of_char[END_MARKER] = index = 0
    for character in characters:
        paragraph_of_char[character.item_id] = index
        # Ink beside a paragraph anchors to the newline that ends it.
        if character.value == "\n":
            index += 1
    return paragraph_bottoms, paragraph_texts, paragraph_of_char


def _collect(group: Group, origin, paragraph_of_char, paragraph_bottoms, page: Page) -> None:
    paragraph_index = None
    if group.anchor_id is not None:
        # rmc knows of anchors that are no character's, which the tablet uses for ink outside the text.
        paragraph_index = paragraph_of_char.get(group.anchor_id.value)
        anchor_y = 0.0 if paragraph_index is None else paragraph_bottoms[paragraph_index]
        origin = (origin[0] + group.anchor_origin_x.value, origin[1] + anchor_y)

    lines_by_tool: dict[str, list[Line]] = {}
    for child in group.children.values():
        if isinstance(child, Group):
            _collect(child, origin, paragraph_of_char, paragraph_bottoms, page)
        elif isinstance(child, GlyphRange):
            page.glyph_ranges.append(child)
        elif isinstance(child, Line) and child.tool not in ERASERS:
            lines_by_tool.setdefault(tool_of(child.tool), []).append(child)

    for tool, lines in lines_by_tool.items():
        page.groups.append(InkGroup(tool, paragraph_index, origin, lines))


def _paragraph_of_highlight(glyph_range: GlyphRange, paragraph_texts: list[str], paragraph_bottoms: list[float]) -> int:
    """The paragraph containing the highlighted words; where several do, the nearest, since wrapped lines shift the estimate."""
    rectangle = glyph_range.rectangles[0]
    center_y = rectangle.y + rectangle.h / 2

    def mismatch_then_distance(index: int) -> tuple[bool, float]:
        paragraph_middle = paragraph_bottoms[index] - DEFAULT_LINE_HEIGHT / 2
        return glyph_range.text not in paragraph_texts[index], abs(paragraph_middle - center_y)

    return min(range(len(paragraph_texts)), key=mismatch_then_distance)


def render_strokes(groups: list[InkGroup]) -> Image.Image:
    """Draw the groups on white, cropped to their content."""
    canvas = Image.new("RGB", (PAGE_WIDTH, PAGE_HEIGHT), "white")
    _draw_groups(ImageDraw.Draw(canvas, "RGBA"), groups)
    x_values, y_values = zip(*(
        _page_point(group, point)
        for group in groups for line in group.lines for point in line.points
    ))
    return canvas.crop((
        int(min(x_values)) - CROP_PADDING, int(min(y_values)) - CROP_PADDING,
        int(max(x_values)) + CROP_PADDING, int(max(y_values)) + CROP_PADDING,
    ))


def render_page(page: Page) -> Image.Image:
    """Draw every stroke and snapped highlight at the page's own size."""
    canvas = Image.new("RGB", (PAGE_WIDTH, PAGE_HEIGHT), "white")
    draw = ImageDraw.Draw(canvas, "RGBA")
    for glyph_range in page.glyph_ranges:
        color = (*RM_PALETTE[glyph_range.color], 110)
        for r in glyph_range.rectangles:
            x = r.x + PAGE_WIDTH / 2
            draw.rectangle((x, r.y, x + r.w, r.y + r.h), fill=color)
    _draw_groups(draw, page.groups)
    return canvas


def _page_point(group: InkGroup, point) -> tuple[float, float]:
    return group.offset[0] + point.x + PAGE_WIDTH / 2, group.offset[1] + point.y


def _draw_groups(draw: ImageDraw.ImageDraw, groups: list[InkGroup]) -> None:
    for group in groups:
        for line in group.lines:
            rgb = RM_PALETTE.get(line.color, RM_PALETTE[PenColor.BLACK])
            if group.tool == "pencil":
                rgb = tuple((channel + 255 * 2) // 3 for channel in rgb)
            alpha = 90 if group.tool == "highlighter" else 255
            points = [_page_point(group, p) for p in line.points]
            width = max(2, round(line.points[0].width / 3))
            draw.line(points, fill=(*rgb, alpha), width=width, joint="curve")
