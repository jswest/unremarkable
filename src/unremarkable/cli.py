import argparse
import logging
from pathlib import Path

from unremarkable.config import DEFAULT_CONFIG_PATH, load_config
from unremarkable.sync import sync
from unremarkable.tablet import Tablet, ssh_runner


def main() -> None:
    parser = argparse.ArgumentParser(prog="unremarkable")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="path to config.toml")
    subcommands = parser.add_subparsers(dest="command", required=True)
    sync_parser = subcommands.add_parser("sync", help="sync the configured vaults with the tablet")
    sync_parser.add_argument(
        "--force-pull",
        action="store_true",
        help="where both sides changed, replace the Obsidian version with the tablet's and keep no conflict copy",
    )
    args = parser.parse_args()

    # rmscene warns about data it doesn't read on every tablet page; that data is preserved
    logging.getLogger("rmscene").setLevel(logging.ERROR)

    config = load_config(args.config)
    tablet = Tablet(config.tablet_host, ssh_runner(config.tablet_host, config.ssh_key))
    outcomes = sync(config, tablet, force_pull=args.force_pull)
    for outcome in outcomes:
        print(f"{outcome.vault}/{outcome.path}: {outcome.what}")
    if not outcomes:
        print("Nothing to sync.")
