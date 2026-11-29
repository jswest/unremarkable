"""Read a page's strokes, sort them by tool, and render them to PNG."""

from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw
from rmc.exporters.svg import TEXT_TOP_Y
from rmc.exporters.writing_tools import RM_PALETTE
from rmscene import SceneTree, read_tree
from rmscene.scene_items import GlyphRange, Group, Line, ParagraphStyle, Pen, PenColor
from rmscene.text import TextDocument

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
    paragraph_tops, paragraph_of_char = _layout_text(tree)
    page = Page()
    _collect(tree.root, (0.0, 0.0), paragraph_of_char, paragraph_tops, page)
    return page


def _layout_text(tree: SceneTree) -> tuple[list[float], dict]:
    """Estimate each paragraph's top y, and map every character ID to its paragraph."""
    paragraph_tops: list[float] = []
    paragraph_of_char: dict = {}
    if tree.root_text is None:
        return paragraph_tops, paragraph_of_char
    top = tree.root_text.pos_y + TEXT_TOP_Y
    paragraphs = TextDocument.from_scene_item(tree.root_text).contents
    for index, paragraph in enumerate(paragraphs):
        paragraph_tops.append(top)
        paragraph_of_char[paragraph.start_id] = index
        for span in paragraph.contents:
            for char_id in span.i:
                paragraph_of_char[char_id] = index
        top += LINE_HEIGHTS.get(paragraph.style.value, DEFAULT_LINE_HEIGHT)
    return paragraph_tops, paragraph_of_char


def _collect(group: Group, origin, paragraph_of_char, paragraph_tops, page: Page) -> None:
    paragraph_index = None
    if group.anchor_id is not None:
        paragraph_index = paragraph_of_char[group.anchor_id.value]
        origin = (
            origin[0] + group.anchor_origin_x.value,
            origin[1] + paragraph_tops[paragraph_index],
        )

    lines_by_tool: dict[str, list[Line]] = {}
    for child in group.children.values():
        if isinstance(child, Group):
            _collect(child, origin, paragraph_of_char, paragraph_tops, page)
        elif isinstance(child, GlyphRange):
            page.glyph_ranges.append(child)
            if paragraph_tops:  # highlights on a PDF page have no typed paragraph
                page.highlights.append((_paragraph_at(child.rectangles[0], paragraph_tops), child.text))
        elif isinstance(child, Line) and child.tool not in ERASERS:
            lines_by_tool.setdefault(tool_of(child.tool), []).append(child)

    for tool, lines in lines_by_tool.items():
        page.groups.append(InkGroup(tool, paragraph_index, origin, lines))


def _paragraph_at(rectangle, paragraph_tops: list[float]) -> int:
    """The paragraph whose estimated lines contain the rectangle's vertical center."""
    center_y = rectangle.y + rectangle.h / 2
    return max(i for i, top in enumerate(paragraph_tops) if top <= center_y)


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
