import argparse
from pathlib import Path

from unremarkable.config import DEFAULT_CONFIG_PATH, load_config


def main() -> None:
    parser = argparse.ArgumentParser(prog="unremarkable")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="path to config.toml")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("sync", help="sync the configured vaults with the tablet")
    args = parser.parse_args()

    config = load_config(args.config)
    for vault in config.vaults:
        print(f"{vault.path} -> {vault.tablet_folder}")
