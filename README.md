# unremarkable

Two-way sync between Obsidian vaults and a reMarkable Paper Pro, over USB. Notes become native notebooks, PDFs come back annotated, and handwriting is transcribed by a local [Ollama](https://ollama.com) model.

## Install

Needs [uv](https://docs.astral.sh/uv/) and Ollama.

```sh
uv tool install git+https://github.com/jswest/unremarkable
ollama pull qwen3.8:27b
```

Update with `uv tool upgrade unremarkable`.

## Set up the tablet (once)

1. Turn on developer mode. **This erases the tablet**, so back it up first.
2. Turn on the USB web interface (Settings → Storage) and plug the tablet in.
3. Make a key and install it. The password is on the tablet, under Settings → General → Help → About → Copyrights and licenses.

```sh
ssh-keygen -t ed25519 -f ~/.ssh/id_remarkable -N ""
cat ~/.ssh/id_remarkable.pub | ssh -o PubkeyAuthentication=no root@10.11.99.1 'mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys'
```

## Configure

`~/.config/unremarkable/config.toml`:

```toml
ssh_key = "~/.ssh/id_remarkable"
ollama_model = "qwen3.8:27b"

[[vaults]]
path = "~/Notes/field-journal"
tablet_folder = "Field Journal"
```

Add a `[[vaults]]` block per vault. Optional: `tablet_host`, and `pen_mode` and `pencil_mode` (`text`, `image` or `ignore`). A note can override the modes in its frontmatter: `unremarkable: {pen: image}`. Paths in a `.unremarked` file at the vault's root (gitignore syntax) don't sync.

## Use

Plug the tablet in, then:

```sh
unremarkable sync
unremarkable sync --force-pull   # where both sides changed, the tablet's version replaces Obsidian's; no copy is kept
```

## What to expect

- **Nothing is deleted** on either side. A file missing from one side is reported.
- **Both sides changed:** Obsidian wins, and the tablet's version is kept as `Name (tablet conflict).md`.
- **Ink:** pen becomes text and pencil a picture, after the paragraph it was drawn beside. You can correct the text; keep it on one line, ending in its `^ink-…`. If an edit removes the words ink belongs to, the old notebook is archived in `_unremarkable` on the tablet.
- **PDFs:** the annotated copy and a `.md` of its highlights go in `_unremarkable/`. If an annotated original changes later, it is sent as `Name (version 2)`. Every sync that writes to the tablet restarts its app; PDFs then can't be fetched until you enter the passcode, and are reported until they can.
- **New on the tablet:** a notebook made in a vault's folder becomes a note. PDFs and books added there are ignored, as is everything outside vault folders.
- **Can't be sent:** an Obsidian edit to a notebook with typed text on no page, or several. It is reported and stays in the vault.

Before syncing from another computer, make sure its vault is up to date: an old copy looks like an edit and overwrites the tablet's text. Don't edit on either side during a sync. An Obsidian edit can make the tablet show a `*` or `_` you typed there as formatting; the Markdown keeps the characters.
