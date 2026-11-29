import json
from pathlib import Path

from rmscene import read_tree
from rmscene.scene_items import GlyphRange, Text
from rmscene.scene_tree import SceneTree
from rmscene.text import TextDocument

from unremarkable.vault import GENERATED_FOLDER


def write_annotated_pdf(vault_path: Path, pdf_path: Path, exported_pdf: bytes, content_path: Path) -> None:
    """Write the annotated copy of `pdf_path` (relative to the vault) and the .md beside it.

    `content_path` is the document's native .content file, with its folder of .rm pages beside it.
    """
    copy_path = vault_path / GENERATED_FOLDER / pdf_path.with_stem(f"{pdf_path.stem} (annotated)")
    copy_path.parent.mkdir(parents=True, exist_ok=True)
    copy_path.write_bytes(exported_pdf)
    copy_path.with_suffix(".md").write_text(annotations_markdown(content_path), encoding="utf-8")


def annotations_markdown(content_path: Path) -> str:
    sections = []
    for page_number_in_copy, (page, scene) in enumerate(_read_pages(content_path), start=1):
        # Pages never drawn or typed on have no .rm file.
        if scene is None:
            continue
        if "redir" in page:
            heading = f"## Page {page['redir']['value'] + 1}"
            passages = [f"> {item.text}" for item in scene.walk() if isinstance(item, GlyphRange)]
        else:
            heading = f"## Note page (page {page_number_in_copy} of the annotated copy)"
            passages = _typed_paragraphs(scene.root_text) if scene.root_text else []
        if passages:
            sections.append("\n\n".join([heading, *passages]) + "\n")
    return "\n".join(sections)


def has_annotations(content_path: Path) -> bool:
    return any(
        scene.root_text or any(scene.walk())  # walk() yields None for erased items
        for _, scene in _read_pages(content_path)
        if scene
    )


def _read_pages(content_path: Path) -> list[tuple[dict, SceneTree | None]]:
    content = json.loads(content_path.read_text(encoding="utf-8"))
    # A PDF this package wrote has no page list until the tablet first opens it.
    pages = content["cPages"]["pages"] if "cPages" in content else []
    return [(page, _read_scene(content_path.with_suffix("") / f"{page['id']}.rm")) for page in pages]


def _read_scene(rm_path: Path) -> SceneTree | None:
    if not rm_path.exists():
        return None
    with open(rm_path, "rb") as rm_file:
        return read_tree(rm_file)


def _typed_paragraphs(text: Text) -> list[str]:
    paragraphs = [str(paragraph).strip() for paragraph in TextDocument.from_scene_item(text).contents]
    return [paragraph for paragraph in paragraphs if paragraph]
