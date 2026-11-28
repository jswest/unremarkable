# unremarkable

Two-way sync between Obsidian vaults and a reMarkable tablet over USB (SSH, developer mode).

- `.md` notes become native typed notebooks on the tablet, and come back as edited Markdown.
- `.pdf` files go over as PDFs and come back as annotated copies.

Work in progress: `sync` currently only loads the config and lists the configured vaults.

## Config

`~/.config/unremarkable/config.toml` (or pass `--config PATH`):

```toml
ssh_key = "~/.ssh/id_remarkable"
ollama_model = "llava:13b"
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
uv run unremarkable --config ./other.toml sync
```
