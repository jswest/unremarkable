"""Bring each vault and its tablet folder into agreement. Nothing is ever deleted on either side."""

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError

from pypdf.errors import PyPdfError

from unremarkable import ink
from unremarkable.config import Config, Vault
from unremarkable.notebook import (
    Paragraph,
    create_notebook,
    markdown_to_paragraphs,
    page_to_paragraphs,
    paragraphs_to_markdown,
)
from unremarkable.notebook_edit import edit_page
from unremarkable.pdf import has_annotations, write_annotated_pdf
from unremarkable.state import NoteRecord, PdfRecord, State, VaultState, dump_state, load_state
from unremarkable.tablet import Entry, Tablet, pages_of, pdf_document_files
from unremarkable.transcribe import InkRecord, carry_ink_blocks, place_ink, strip_ink_blocks
from unremarkable.vault import GENERATED_FOLDER, VaultFile, read_overrides, scan_vault


@dataclass
class Outcome:
    vault: str
    path: str
    what: str


@dataclass
class NotebookPage:
    path: Path
    paragraphs: list[Paragraph]
    ink: ink.Page


@dataclass
class Notebook:
    pages: list[NotebookPage]

    @property
    def paragraphs(self) -> list[Paragraph]:
        typed = [paragraph for page in self.pages for paragraph in page.paragraphs]
        return typed or markdown_to_paragraphs("")

    @property
    def text(self) -> str:
        return paragraphs_to_markdown(self.paragraphs)

    def ink_by_line(self) -> list[list[ink.InkGroup]]:
        """Each page's ink, with paragraph indexes counted through the whole notebook."""
        groups_by_page = []
        first_line = 0
        for page in self.pages:
            groups_by_page.append(
                [
                    replace(group, paragraph_index=first_line + group.paragraph_index)
                    if group.paragraph_index is not None
                    else group
                    for group in page.ink.groups
                ]
            )
            first_line += len(page.paragraphs)
        return groups_by_page

    def ink_without_lines(self) -> list[list[ink.InkGroup]]:
        return [[replace(group, paragraph_index=None) for group in page.ink.groups] for page in self.pages]


def sync(config: Config, tablet: Tablet, force_pull: bool = False) -> list[Outcome]:
    stored_state = tablet.read_state()
    state: State = load_state(stored_state) if stored_state else {}
    entries = tablet.list_entries()
    vault_syncs = []
    try:
        with TemporaryDirectory() as pulled_dir:
            for vault in config.vaults:
                vault_state = state.setdefault(vault.tablet_folder, VaultState())
                vault_sync = VaultSync(config, vault, vault_state, tablet, entries, Path(pulled_dir), force_pull)
                vault_syncs.append(vault_sync)
                vault_sync.run()
    finally:
        if any(vault_sync.needs_restart for vault_sync in vault_syncs):
            tablet.restart_xochitl()
    # Last, so that after a crash the next sync compares both sides again instead of trusting a half-finished one.
    new_state = dump_state(state)
    if new_state != stored_state:
        tablet.write_state(new_state)
    return [outcome for vault_sync in vault_syncs for outcome in vault_sync.outcomes]


class VaultSync:
    def __init__(
        self,
        config: Config,
        vault: Vault,
        state: VaultState,
        tablet: Tablet,
        entries: list[Entry],
        pulled_dir: Path,
        force_pull: bool,
    ):
        self.config = config
        self.vault = vault
        self.state = state
        self.tablet = tablet
        self.entries = entries
        self.pulled_dir = pulled_dir
        self.force_pull = force_pull
        self.outcomes: list[Outcome] = []
        self.needs_restart = False

        self.documents: dict[str, Entry] = {}
        self.document_folders: dict[str, Path] = {}
        self.folder_ids: dict[Path, str] = {}
        for entry in entries:
            if entry.type == "CollectionType" and entry.parent_id == "" and entry.name == vault.tablet_folder:
                self._map_folder(entry.id, Path())

        records = [*state.notes.values(), *state.pdfs.values()]
        known_ids = {record.document_id for record in records} | set(state.set_aside)
        self.unclaimed_types = {
            document_id: self._read_content(document_id)["fileType"]
            for document_id in self.documents
            if document_id not in known_ids
        }

    def run(self) -> None:
        vault_files = scan_vault(self.vault.path)
        for vault_file in vault_files:
            if vault_file.kind == ".md":
                self._sync_note(vault_file.relative_path)
            else:
                try:
                    self._sync_pdf(vault_file)
                except PyPdfError:
                    self._report(vault_file.relative_path, "not sent: the PDF is damaged or needs a password")
        self._report_missing_from_vault({vault_file.relative_path.as_posix() for vault_file in vault_files})
        for document_id, file_type in self.unclaimed_types.items():
            if file_type == "notebook":
                self._pull_new_note(document_id)
            else:
                self.state.set_aside.append(document_id)
                path = self.document_folders[document_id] / self.documents[document_id].name
                self._report(path, f"ignored on the tablet: a {file_type} added there is not synced")

    def _sync_note(self, path: Path) -> None:
        markdown = (self.vault.path / path).read_text(encoding="utf-8")
        record = self.state.notes.get(path.as_posix())
        if record is None:
            document_id = self._claim_notebook(path)
            if document_id is None:
                self._create_notebook(path, markdown)
                return
        else:
            document_id = record.document_id
            if document_id not in self.documents:
                self._report(path, "missing from the tablet folder; left alone")
                return
            if markdown == record.markdown and self.documents[document_id].modified == record.modified:
                return

        notebook = self._read_notebook(document_id)
        vault_text = strip_ink_blocks(markdown)
        vault_changed = record is None or vault_text != strip_ink_blocks(record.markdown)
        tablet_changed = record is None or notebook.text != record.tablet_text
        agrees = notebook.paragraphs == markdown_to_paragraphs(vault_text)
        base_text = strip_ink_blocks(record.markdown) if record else vault_text
        tablet_version = paragraphs_to_markdown(notebook.paragraphs, base_text)

        new_text = vault_text
        if vault_changed and tablet_changed and agrees:
            # An earlier sync stopped after moving this note, perhaps before the tablet was restarted.
            self.needs_restart = True
        elif tablet_changed and (self.force_pull or not vault_changed):
            new_text = tablet_version
        elif vault_changed and not agrees:
            if tablet_changed:
                self._write_conflict_copy(path, tablet_version)
            edited_notebook = self._push_text(path, document_id, notebook, vault_text)
            if edited_notebook is None:
                self._keep_edit_pending(path, document_id, notebook, markdown, tablet_version, record)
                return
            notebook = edited_notebook
        self._finish_note(path, document_id, notebook, markdown, new_text, record)

    def _finish_note(
        self,
        path: Path,
        document_id: str,
        notebook: Notebook,
        old_markdown: str | None,
        new_text: str,
        record: NoteRecord | None,
    ) -> None:
        """Put the notebook's ink into the new text, write the note if that changes it, and record both sides."""
        markdown, ink_records = self._place_ink(
            path, carry_ink_blocks(old_markdown or "", new_text), notebook.ink_by_line(), record
        )
        if markdown != old_markdown:
            self._write_note(path, markdown)
            self._report(path, "new from the tablet" if old_markdown is None else "updated from the tablet")
        modified = self.documents[document_id].modified
        self.state.notes[path.as_posix()] = NoteRecord(document_id, modified, markdown, notebook.text, ink_records)

    def _keep_edit_pending(
        self,
        path: Path,
        document_id: str,
        notebook: Notebook,
        markdown: str,
        tablet_version: str,
        record: NoteRecord | None,
    ) -> None:
        """Take the notebook's ink, but leave the vault's edit looking unsynced."""
        self._report(path, "edit not sent: only a notebook with typed text on exactly one page can be edited")
        new_markdown, ink_records = self._place_ink(path, markdown, notebook.ink_without_lines(), record)
        if new_markdown != markdown:
            self._write_note(path, new_markdown)
            self._report(path, "updated from the tablet")
        modified = self.documents[document_id].modified
        self.state.notes[path.as_posix()] = NoteRecord(
            document_id, modified, tablet_version, notebook.text, ink_records
        )

    def _place_ink(
        self, path: Path, markdown: str, groups_by_page: list[list[ink.InkGroup]], record: NoteRecord | None
    ) -> tuple[str, dict[str, InkRecord]]:
        overrides = read_overrides(markdown)
        placement = place_ink(
            markdown,
            groups_by_page,
            overrides.get("pen", self.config.pen_mode),
            overrides.get("pencil", self.config.pencil_mode),
            self.config.ollama_model,
            record.ink if record else {},
            self.vault.path,
        )
        for block_id in placement.conflicts:
            self._report(path, f"handwriting changed after you corrected ^{block_id}; kept both")
        return placement.markdown, placement.records

    def _create_notebook(self, path: Path, markdown: str) -> None:
        text = strip_ink_blocks(markdown)
        document_id, files = create_notebook(text, path.stem, self._ensure_folder(path.parent))
        self._write_document(files)
        tablet_text = paragraphs_to_markdown(markdown_to_paragraphs(text))
        self.state.notes[path.as_posix()] = NoteRecord(
            document_id, _modified(files, document_id), markdown, tablet_text
        )
        self._report(path, "new on the tablet")

    def _pull_new_note(self, document_id: str) -> None:
        wanted_path = self.document_folders[document_id] / f"{_file_name(self.documents[document_id].name)}.md"
        path = self._unused_path(wanted_path)
        notebook = self._read_notebook(document_id)
        self._finish_note(path, document_id, notebook, None, notebook.text, None)

    def _push_text(self, path: Path, document_id: str, notebook: Notebook, text: str) -> Notebook | None:
        """The notebook with its text replaced, or None where the text has no single page to go on."""
        typed_pages = [page for page in notebook.pages if page.paragraphs]
        if len(typed_pages) != 1:
            return None
        page = typed_pages[0]
        edited = edit_page(page.path.read_bytes(), text, page.ink.highlights)
        if edited.removes_inked_anchor:
            self._archive(path, document_id)
        self._write_document({f"{document_id}/{page.path.name}": edited.rm_page})
        page.path.write_bytes(edited.rm_page)
        self._report(path, "sent to the tablet")
        return self._read_notebook(document_id)

    def _archive(self, path: Path, document_id: str) -> None:
        """Copy the notebook as it is on the tablet into a tablet folder that never syncs."""
        pulled = self._pull(document_id)
        archive_id = str(uuid.uuid4())
        files = {
            file.relative_to(pulled).as_posix().replace(document_id, archive_id, 1): file.read_bytes()
            for file in pulled.rglob("*")
            if file.is_file()
        }
        metadata = json.loads(files[f"{archive_id}.metadata"])
        metadata["visibleName"] += f" (archived {datetime.now():%Y-%m-%d %H.%M.%S})"
        metadata["parent"] = self._ensure_folder(Path(GENERATED_FOLDER))
        files[f"{archive_id}.metadata"] = json.dumps(metadata, indent=4).encode()
        self._write_document(files)
        self._report(path, f"ink lost its place; old notebook archived as {metadata['visibleName']}")

    def _write_conflict_copy(self, path: Path, markdown: str) -> None:
        copy_path = self._unused_path(path.with_stem(f"{path.stem} (tablet conflict)"))
        self._write_note(copy_path, markdown)
        self._report(path, f"changed on both sides; the tablet's version is in {copy_path.name}")

    def _sync_pdf(self, vault_file: VaultFile) -> None:
        path = vault_file.relative_path
        pdf = (self.vault.path / path).read_bytes()
        record = self.state.pdfs.get(path.as_posix())
        if record is None:
            record = self._claim_pdf(vault_file)
            if record is None:
                self._create_pdf(path, pdf, vault_file.content_hash, path.stem)
                return
        elif record.document_id not in self.documents:
            self._report(path, "missing from the tablet folder; left alone")
            return

        entry = self.documents[record.document_id]
        vault_changed = vault_file.content_hash != record.content_hash
        if not vault_changed and entry.modified == record.modified:
            return

        pulled = self._pull(entry.id)
        content_path = pulled / f"{entry.id}.content"
        annotated = has_annotations(content_path)
        annotations_hash = _annotations_hash(pulled)
        if annotated and annotations_hash != record.annotations_hash:
            try:
                exported = self.tablet.export_pdf(entry.id)
            except HTTPError:
                raise
            except URLError:
                self._report(path, "not updated: unlock the tablet and turn on its USB web interface")
                return
            write_annotated_pdf(self.vault.path, path.with_stem(record.copy_stem), exported, content_path)
            self._report(path, "annotated copy updated from the tablet")

        if vault_changed and annotated:
            self._create_pdf(path, pdf, vault_file.content_hash, self._next_version_name(path))
            self.state.set_aside.append(entry.id)
        elif vault_changed:
            _, files = pdf_document_files(pdf, entry.name, entry.parent_id, entry.id)
            self._write_document(files)
            self.state.pdfs[path.as_posix()] = PdfRecord(
                entry.id, _modified(files, entry.id), vault_file.content_hash, annotations_hash, record.copy_stem
            )
            self._report(path, "sent to the tablet")
        else:
            self.state.pdfs[path.as_posix()] = replace(
                record, modified=entry.modified, annotations_hash=annotations_hash
            )

    def _create_pdf(self, path: Path, pdf: bytes, content_hash: str, name: str) -> None:
        document_id, files = pdf_document_files(pdf, name, self._ensure_folder(path.parent))
        self._write_document(files)
        no_annotations = hashlib.sha256().hexdigest()
        self.state.pdfs[path.as_posix()] = PdfRecord(
            document_id, _modified(files, document_id), content_hash, no_annotations, name
        )
        self._report(path, f"new on the tablet as {name}")

    def _next_version_name(self, path: Path) -> str:
        names = {
            entry.name for entry in self.documents.values() if self.document_folders[entry.id] == path.parent
        }
        candidates = (f"{path.stem} (version {number})" for number in count(2))
        return next(name for name in candidates if name not in names)

    def _claim_notebook(self, path: Path) -> str | None:
        for document_id, file_type in self.unclaimed_types.items():
            name = f"{_file_name(self.documents[document_id].name)}.md"
            if file_type == "notebook" and self.document_folders[document_id] / name == path:
                del self.unclaimed_types[document_id]
                return document_id
        return None

    def _claim_pdf(self, vault_file: VaultFile) -> PdfRecord | None:
        """A tablet PDF that an earlier sync sent but didn't record."""
        for document_id, file_type in self.unclaimed_types.items():
            if file_type == "pdf" and self.document_folders[document_id] == vault_file.relative_path.parent:
                pdf = (self._pull(document_id) / f"{document_id}.pdf").read_bytes()
                if hashlib.sha256(pdf).hexdigest() == vault_file.content_hash:
                    del self.unclaimed_types[document_id]
                    self.needs_restart = True
                    copy_stem = _file_name(self.documents[document_id].name)
                    return PdfRecord(document_id, 0, vault_file.content_hash, "", copy_stem)
        return None

    def _report_missing_from_vault(self, vault_paths: set[str]) -> None:
        for records in (self.state.notes, self.state.pdfs):
            for path in [path for path in records if path not in vault_paths]:
                if records[path].document_id in self.documents:
                    self._report(Path(path), "missing from the vault (deleted, moved or ignored); left on the tablet")
                else:
                    del records[path]

    def _map_folder(self, folder_id: str, path: Path) -> None:
        self.folder_ids[path] = folder_id
        if path.name == GENERATED_FOLDER:
            return
        for entry in self.entries:
            if entry.parent_id == folder_id and entry.type == "CollectionType":
                self._map_folder(entry.id, path / _file_name(entry.name))
            elif entry.parent_id == folder_id:
                self.documents[entry.id] = entry
                self.document_folders[entry.id] = path

    def _ensure_folder(self, path: Path) -> str:
        if path not in self.folder_ids:
            is_vault_folder = path == Path()
            name = self.vault.tablet_folder if is_vault_folder else path.name
            parent_id = "" if is_vault_folder else self._ensure_folder(path.parent)
            self.folder_ids[path] = self.tablet.create_folder(name, parent_id)
            self.needs_restart = True
        return self.folder_ids[path]

    def _pull(self, document_id: str) -> Path:
        pulled = self.pulled_dir / document_id
        if not pulled.exists():
            self.tablet.pull_document(document_id, pulled)
        return pulled

    def _read_content(self, document_id: str) -> dict:
        return json.loads((self._pull(document_id) / f"{document_id}.content").read_text(encoding="utf-8"))

    def _read_notebook(self, document_id: str) -> Notebook:
        pages = []
        for page in pages_of(self._read_content(document_id)):
            rm_path = self._pull(document_id) / document_id / f"{page['id']}.rm"
            if rm_path.exists():
                page_ink = ink.read_page(rm_path)
                paragraphs = page_to_paragraphs(rm_path.read_bytes(), page_ink.highlights)
                pages.append(NotebookPage(rm_path, paragraphs, page_ink))
        return Notebook(pages)

    def _write_document(self, files: dict[str, bytes]) -> None:
        self.tablet.write_document(files)
        self.needs_restart = True

    def _write_note(self, path: Path, markdown: str) -> None:
        full_path = self.vault.path / path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(markdown, encoding="utf-8")

    def _unused_path(self, path: Path) -> Path:
        numbered = (path.with_stem(f"{path.stem} {number}") for number in count(2))
        candidate = path
        while (self.vault.path / candidate).exists() or candidate.as_posix() in self.state.notes:
            candidate = next(numbered)
        return candidate

    def _report(self, path: Path, what: str) -> None:
        self.outcomes.append(Outcome(self.vault.tablet_folder, str(path), what))


def _file_name(visible_name: str) -> str:
    return visible_name.replace("/", "-")


def _modified(files: dict[str, bytes], document_id: str) -> int:
    return int(json.loads(files[f"{document_id}.metadata"])["lastModified"])


def _annotations_hash(pulled: Path) -> str:
    digest = hashlib.sha256()
    for rm_path in sorted(pulled.rglob("*.rm")):
        digest.update(rm_path.read_bytes())
    return digest.hexdigest()
