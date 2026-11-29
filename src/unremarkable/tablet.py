import io
import json
import shlex
import subprocess
import tarfile
import time
import urllib.request
import uuid
from dataclasses import dataclass
from itertools import count, islice, product
from pathlib import Path
from string import ascii_lowercase
from typing import Callable

from pypdf import PdfReader

XOCHITL_DIR = "/home/root/.local/share/remarkable/xochitl"
STAGING_DIR = "/home/root/.unremarkable-staging"
STATE_PATH = "/home/root/.unremarkable-state"

STATE_MISSING_EXIT_CODE = 44

# Runs a shell command on the tablet, feeding it the given stdin and returning its stdout.
# Raises subprocess.CalledProcessError on a non-zero exit. Swap it to change how the tablet is reached.
RunOnTablet = Callable[[str, bytes], bytes]


@dataclass
class Entry:
    id: str
    name: str
    parent_id: str
    type: str  # "DocumentType" or "CollectionType" (a folder)
    modified: int  # milliseconds since the epoch


@dataclass
class Tablet:
    host: str
    run: RunOnTablet
    xochitl_dir: str = XOCHITL_DIR
    staging_dir: str = STAGING_DIR
    state_path: str = STATE_PATH

    def list_entries(self) -> list[Entry]:
        """Every document and folder outside the trash, read in one round trip."""
        metadata_tar = self.run(
            f"cd {shlex.quote(self.xochitl_dir)} && find . -maxdepth 1 -name '*.metadata' | tar cf - -T -", b""
        )
        entries = []
        with tarfile.open(fileobj=io.BytesIO(metadata_tar)) as archive:
            for member in archive:
                metadata = json.load(archive.extractfile(member))
                if metadata.get("deleted") or metadata["parent"] == "trash":
                    continue
                entries.append(
                    Entry(
                        id=Path(member.name).stem,
                        name=metadata["visibleName"],
                        parent_id=metadata["parent"],
                        type=metadata["type"],
                        modified=int(metadata["lastModified"]),
                    )
                )
        return entries

    def create_folder(self, name: str, parent_id: str) -> str:
        folder_id = str(uuid.uuid4())
        self.write_document(
            {
                f"{folder_id}.metadata": _metadata_bytes(name, parent_id, "CollectionType"),
                f"{folder_id}.content": b"{}",
            }
        )
        return folder_id

    def pull_document(self, document_id: str, into_dir: Path) -> None:
        """Copy every file of the document into `into_dir`, laid out as in the xochitl directory."""
        quoted_id = shlex.quote(document_id)
        document_tar = self.run(
            f"cd {shlex.quote(self.xochitl_dir)} && "
            f"find . -maxdepth 1 \\( -name {quoted_id} -o -name {shlex.quote(document_id + '.*')} \\) "
            "| tar cf - -T -",
            b"",
        )
        into_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(document_tar)) as archive:
            archive.extractall(into_dir, filter="data")

    def write_document(self, files: dict[str, bytes]) -> None:
        """Create a document, or replace one under the same UUID; files not given are left alone.

        `files` is keyed by path relative to the xochitl directory. Everything is staged on the
        tablet first, then renamed into place with the .content and .metadata last, so a dropped
        connection never leaves a half-written document.
        """
        archive_buffer = io.BytesIO()
        with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
            for path, data in files.items():
                member = tarfile.TarInfo(path)
                member.size = len(data)
                member.mtime = int(time.time())
                archive.addfile(member, io.BytesIO(data))

        xochitl_dir, staging_dir = shlex.quote(self.xochitl_dir), shlex.quote(self.staging_dir)
        self.run(
            f"""set -e
rm -rf {staging_dir}; mkdir -p {staging_dir}
tar xf - -C {staging_dir}
cd {staging_dir}
find . -type d | while read -r folder; do mkdir -p {xochitl_dir}/"$folder"; done
move_files() {{ while read -r file; do mv "$file" {xochitl_dir}/"$file"; done; }}
find . -type f ! -name '*.content' ! -name '*.metadata' | move_files
find . -type f -name '*.content' | move_files
find . -type f -name '*.metadata' | move_files
cd /; rm -rf {staging_dir}""",
            archive_buffer.getvalue(),
        )

    def restart_xochitl(self) -> None:
        # systemd reboots the tablet on the fifth start in ten minutes unless the count is reset.
        self.run("systemctl reset-failed xochitl && systemctl restart xochitl", b"")

    def read_state(self) -> bytes | None:
        state_path = shlex.quote(self.state_path)
        try:
            return self.run(f"test -f {state_path} || exit {STATE_MISSING_EXIT_CODE}; cat {state_path}", b"")
        except subprocess.CalledProcessError as error:
            if error.returncode == STATE_MISSING_EXIT_CODE:
                return None
            raise

    def write_state(self, state: bytes) -> None:
        state_path = shlex.quote(self.state_path)
        self.run(f"cat > {state_path}.tmp && mv {state_path}.tmp {state_path}", state)

    def export_pdf(self, document_id: str) -> bytes:
        """The tablet's own annotated PDF, from the USB web interface."""
        without_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with without_proxy.open(f"http://{self.host}/download/{document_id}/pdf") as response:
            return response.read()


def ssh_runner(host: str, ssh_key: Path) -> RunOnTablet:
    def run(command: str, stdin: bytes) -> bytes:
        return subprocess.run(
            [
                "ssh",
                "-i", str(ssh_key),
                "-o", "IdentitiesOnly=yes",
                "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                f"root@{host}",
                command,
            ],
            input=stdin,
            capture_output=True,
            check=True,
        ).stdout

    return run


def pdf_document_files(
    pdf: bytes, visible_name: str, parent_id: str, document_id: str | None = None
) -> tuple[str, dict[str, bytes]]:
    """A PDF's files, keyed like notebook.create_notebook's. Pass `document_id` to replace a PDF."""
    document_id = document_id or str(uuid.uuid4())
    page_count = len(PdfReader(io.BytesIO(pdf)).pages)
    content = {
        # Without a page list the tablet keeps the PDF in an older format.
        "cPages": {
            "lastOpened": {"timestamp": "0:0", "value": ""},
            "original": {"timestamp": "1:1", "value": page_count},
            "pages": [
                {
                    "id": str(uuid.uuid4()),
                    "idx": {"timestamp": "1:2", "value": sort_key},
                    "redir": {"timestamp": "1:2", "value": page_index},
                }
                for page_index, sort_key in enumerate(_page_sort_keys(page_count))
            ],
            "uuids": [{"first": str(uuid.uuid4()), "second": 1}],
        },
        "fileType": "pdf",
        "formatVersion": 2,
        "pageCount": page_count,
    }
    return document_id, {
        f"{document_id}.pdf": pdf,
        f"{document_id}.content": json.dumps(content, indent=4).encode(),
        f"{document_id}.metadata": _metadata_bytes(visible_name, parent_id, "DocumentType"),
    }


def pages_of(content: dict) -> list[dict]:
    """A document's pages, without those deleted on the tablet, which it keeps in the list."""
    return [page for page in content["cPages"]["pages"] if not page.get("deleted", {}).get("value")]


def _page_sort_keys(page_count: int) -> list[str]:
    """The tablet's own "ba", "bb", ..., with more letters where 26 pages aren't enough.

    Keys are all of one length, so that there is room between any two for a page added on the tablet.
    """
    letter_count = next(length for length in count(1) if 26**length >= page_count)
    letters = islice(product(ascii_lowercase, repeat=letter_count), page_count)
    return ["b" + "".join(suffix) for suffix in letters]


def _metadata_bytes(visible_name: str, parent_id: str, type: str) -> bytes:
    metadata = {
        "lastModified": str(int(time.time() * 1000)),
        "parent": parent_id,
        "pinned": False,
        "type": type,
        "visibleName": visible_name,
    }
    return json.dumps(metadata, indent=4).encode()
