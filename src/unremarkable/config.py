import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "unremarkable" / "config.toml"

@dataclass
class Vault:
    path: Path
    tablet_folder: str


@dataclass
class Config:
    vaults: list[Vault]
    ssh_key: Path
    ollama_model: str
    tablet_host: str = "10.11.99.1"
    pen_mode: str = "text"
    pencil_mode: str = "image"


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Config:
    with open(path, "rb") as config_file:
        raw = tomllib.load(config_file)

    vaults = [
        Vault(path=Path(vault["path"]).expanduser(), tablet_folder=vault["tablet_folder"])
        for vault in raw["vaults"]
    ]
    settings = {key: value for key, value in raw.items() if key != "vaults"}
    return Config(
        vaults=vaults,
        ssh_key=Path(settings.pop("ssh_key")).expanduser(),
        ollama_model=settings.pop("ollama_model"),
        **settings,
    )
