# unremarkable

Two-way sync between Obsidian vaults and a reMarkable tablet over USB (SSH, developer mode).

- `.md` notes become native typed notebooks on the tablet, and come back as edited Markdown.
- `.pdf` files go over as PDFs and come back as annotated copies.

## The tablet

It must be in developer mode (for SSH), plugged in over USB, with the USB web interface on and, for PDFs with markup, unlocked: they are exported through that interface, which is off until the passcode is entered. Handwriting is transcribed by a local [Ollama](https://ollama.com) model.

## What `sync` does

- Each vault is mirrored as a folder on the tablet. A change on one side is copied to the other. Nothing is ever deleted on either side; a file missing from one is reported and left alone.
- Notes are edited in place on the tablet, so ink stays with its words. If an edit removes the words ink belongs to, the old notebook is first copied into `_unremarkable` in the vault's tablet folder, which never syncs.
- If a note changed on both sides, the Obsidian version wins and the tablet's is kept beside it as `Name (tablet conflict).md`, which the next sync sends to the tablet as a note of its own. With `--force-pull` the tablet's version replaces the Obsidian one and there is no copy.
- Pen becomes text and pencil becomes a picture, after the paragraph they were drawn beside. You can correct the text; keep it on one line, with the `^ink-…` at its end. A note's frontmatter can override the modes with `unremarkable: {pen: image, pencil: ignore}`.
- An Obsidian edit anywhere in a note can make the tablet show a `*` or `_` typed on it as formatting; the Markdown file keeps the characters.
- A notebook created in the vault's tablet folder becomes a note. PDFs and books added there, and documents anywhere else, are ignored.
- An annotated PDF comes back as a copy in `_unremarkable/`, with a `.md` of its highlights and typed note pages. If the original changes after that, it is sent as `Name (version 2)` and the annotated one is left alone.
- An Obsidian edit to a notebook with typed text on no page, or on several, can't be sent. It is reported each time, and stays in the vault.
- Files and folders listed in `.unremarked` at the vault's root (gitignore syntax) don't sync.

What was last synced is recorded on the tablet, so any computer can sync next. Make sure the vault is up to date on a computer before syncing from it: an out-of-date copy looks like an edit and overwrites the tablet's text. Don't edit on the tablet while a sync is running.

## Config

`~/.config/unremarkable/config.toml` (or pass `--config PATH`):

```toml
ssh_key = "~/.ssh/id_remarkable"
ollama_model = "qwen3.8:27b-mlx"
tablet_host = "10.11.99.1"   # optional
pen_mode = "text"            # optional: text | image | ignore
pencil_mode = "image"        # optional: text | image | ignore

[[vaults]]
path = "~/Notes/field-journal"
tablet_folder = "Field Journal"

[[vaults]]
path = "~/Notes/recipes"
tablet_folder = "Recipes"
```

## Run

```sh
uv sync
uv run unremarkable sync
uv run unremarkable sync --force-pull
uv run unremarkable --config ./other.toml sync
```
