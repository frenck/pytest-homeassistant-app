"""The configuration of an app."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from platform import machine
from typing import TYPE_CHECKING, Any

import yaml

from .validation import read_config

if TYPE_CHECKING:
    from pathlib import Path

CONFIG_FILES = ("config.yaml", "config.yml", "config.json")

# What an app can have mapped, and where it ends up
MAPS = {
    "addon_config": "/config",
    "addons": "/addons",
    "all_addon_configs": "/addon_configs",
    "all_app_configs": "/app_configs",
    "app_config": "/config",
    "backup": "/backup",
    "config": "/config",
    "data": "/data",
    "homeassistant_config": "/homeassistant",
    "local_apps": "/local_apps",
    "media": "/media",
    "share": "/share",
    "ssl": "/ssl",
}


# If an app has more than one of these mapped, the Supervisor leaves out the others
REPLACES = {
    "all_app_configs": ("all_addon_configs",),
    "app_config": ("addon_config",),
    "config": ("addon_config", "app_config", "homeassistant_config"),
    "local_apps": ("addons",),
}

# The `startup` of an app that does something, and stops when that is done
RUNS_ONCE = "once"

# What Home Assistant calls the kind of processor of this machine
ARCHITECTURE = {"arm64": "aarch64", "x86_64": "amd64"}.get(machine(), machine())

WEBUI = re.compile(
    r"(?:(?P<scheme>https?)|\[PROTO:(?P<option>\w+)\])"
    r"://\[HOST\]:\[PORT:(?P<port>\d+)\](?P<path>.*)"
)
WATCHDOG = re.compile(
    r"(?:(?P<scheme>https?|tcp)|\[PROTO:(?P<option>\w+)\])"
    r"://\[HOST\]:(?:\[PORT:)?(?P<port>\d+)\]?(?P<path>.*)"
)


@dataclass(frozen=True)
class WebUI:
    """Where the web interface of an app is."""

    port: str
    ssl: bool
    # The option that tells if it uses SSL, instead of always or never
    ssl_option: str | None
    # The page that it opens, like `/` or `/admin.html?lang=en`
    path: str


@dataclass(frozen=True)
class Watchdog:
    """What the Supervisor asks, to find out if an app still works."""

    # Like `80/tcp`
    port: str
    # That is `http`, `https` or `tcp`, or nothing if an option tells if it uses SSL
    scheme: str | None
    ssl_option: str | None
    path: str


def _find_dockerfile(folder: Path) -> Path:
    """Return the file to build an app with, which can be only for this processor."""
    special = folder / f"Dockerfile.{ARCHITECTURE}"
    return special if special.exists() else folder / "Dockerfile"


class AppNotFoundError(Exception):
    """There is no app in a folder, or more than one."""


def complete_ports(ports: dict[str, int | None]) -> dict[str, int | None]:
    """Return ports by names like `80/tcp`, as it can be left out if it's TCP."""
    return {
        name if "/" in name else f"{name}/tcp": port for name, port in ports.items()
    }


@dataclass(frozen=True)
class AppConfig:
    """The configuration of an app, and the folder it is in."""

    folder: Path
    # Exactly what is in the `config.yaml`
    data: dict[str, Any]
    # What was read from that the last time, and from what
    _cleaned: dict[str, Any] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    @classmethod
    def find(cls, folder: Path, *, build: bool = True) -> AppConfig:
        """Find the app in a folder, or in one of the folders inside it.

        Without having to build it, a configuration that has a slug is enough.
        """
        found = [
            path
            for name in CONFIG_FILES
            for path in (folder / name, *sorted(folder.glob(f"*/{name}")))
            if path.is_file()
            and (_find_dockerfile(path.parent).is_file() or not build)
            and "slug" in cls._read(path)
        ]
        if len(found) != 1:
            names = ", ".join(str(path.parent) for path in found) or "none"
            msg = (
                f"Expected one app (a folder with a config.yaml and a Dockerfile) in"
                f" {folder}, but found: {names}"
            )
            raise AppNotFoundError(msg)

        return cls(folder=found[0].parent, data=cls._read(found[0]))

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        """Read a configuration, which can be of something else than an app."""
        # JSON is YAML as well, except for tabs
        load = json.loads if path.suffix == ".json" else yaml.safe_load
        data = load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    @property
    def cleaned(self) -> dict[str, Any]:
        """The configuration like the Supervisor reads it.

        For example, `ingress: "yes"` is `True` here. What the Supervisor does not accept
        is not in there.
        """
        # A test can change something in `data`, to see what the app does with that
        # As text, because 1 and `True` are equal
        if self._cleaned.get("from") != (text := repr(self.data)):
            self._cleaned["from"] = text
            self._cleaned["to"] = read_config(self.data)
        cleaned: dict[str, Any] = self._cleaned["to"]
        return cleaned

    @property
    def dockerfile(self) -> Path:
        """The file to build the app with, which can be only for this processor."""
        return _find_dockerfile(self.folder)

    @property
    def slug(self) -> str:
        """The slug, including that of the repository, like the Supervisor has it."""
        return f"local_{self.data['slug']}"

    @property
    def hostname(self) -> str:
        """The name other apps can reach it by."""
        return self.slug.replace("_", "-")

    @property
    def options(self) -> dict[str, Any]:
        """The default options."""
        return dict(self.cleaned.get("options", {}))

    @property
    def has_ssl_option(self) -> bool:
        """Whether users can turn SSL on and off, with an option called `ssl`."""
        schema = self.cleaned.get("schema")
        kind = schema.get("ssl") if isinstance(schema, dict) else None
        return kind in ("bool", "bool?")

    @property
    def ports(self) -> dict[str, int | None]:
        """The ports by their number in the app, and what they are published as."""
        return complete_ports(self.cleaned.get("ports", {}))

    def shorten_ports(self, ports: dict[str, int | None]) -> dict[str, int | None]:
        """Return ports by the names of the configuration, which the Supervisor uses.

        That can be `80` as well, for what is `80/tcp` everywhere else.
        """
        names = self.cleaned.get("ports", {})
        return {
            short if (short := name.removesuffix("/tcp")) in names else name: port
            for name, port in ports.items()
        }

    @property
    def host_network(self) -> bool:
        """Whether the app uses the network of the host."""
        return bool(self.cleaned.get("host_network"))

    @property
    def startup(self) -> str:
        """When Home Assistant starts the app, or `once` if it stops by itself."""
        return str(self.cleaned.get("startup", "application"))

    @property
    def stop_timeout(self) -> int:
        """How many seconds the app gets to stop, before it is killed."""
        return int(self.cleaned.get("timeout", 10))

    @property
    def ingress(self) -> bool:
        """Whether the app has Ingress."""
        return bool(self.cleaned.get("ingress"))

    @property
    def ingress_port(self) -> int | None:
        """The port for Ingress. The Supervisor picks one if it's 0."""
        if not self.ingress:
            return None
        return self.cleaned.get("ingress_port", 8099) or 62099

    @property
    def ingress_entry(self) -> str:
        """The page that is opened with Ingress."""
        return f"/{self.cleaned.get('ingress_entry', '')}"

    @property
    def image(self) -> str:
        """The image that users get, which is empty if they have to build it."""
        if not (name := self.cleaned.get("image")):
            return ""
        return f"{name.replace('{arch}', ARCHITECTURE)}:{self.cleaned['version']}"

    @property
    def webui(self) -> WebUI | None:
        """The link to the web interface of an app, if it has that."""
        match = WEBUI.fullmatch(self.cleaned.get("webui", ""))
        if not match:
            return None
        return WebUI(
            port=f"{match['port']}/tcp",
            ssl=match["scheme"] == "https",
            ssl_option=match["option"],
            path=match["path"] or "/",
        )

    @property
    def watchdog(self) -> Watchdog | None:
        """What the Supervisor asks to find out if the app still works, if it has that."""
        match = WATCHDOG.fullmatch(self.cleaned.get("watchdog", ""))
        if not match:
            return None
        return Watchdog(
            port=f"{match['port']}/tcp",
            scheme=match["scheme"],
            ssl_option=match["option"],
            path=match["path"],
        )

    @property
    def folders(self) -> dict[str, tuple[str, bool]]:
        """What is mapped by the path in the app: the type, and if it can write to it."""
        mapped = {"data": ("/data", True)}
        for entry in self.cleaned.get("map", []):
            kind = entry["type"]
            path = entry.get("path") or MAPS[kind]
            mapped[kind] = (path, not entry.get("read_only", True))
        # An app can move its own data, but it can always write to it
        mapped["data"] = (mapped["data"][0], True)
        for kind, others in REPLACES.items():
            if kind in mapped:
                for other in others:
                    mapped.pop(other, None)
        return {path: (kind, writable) for kind, (path, writable) in mapped.items()}

    @property
    def data_folder(self) -> str:
        """Where the app finds its own data, with the file with its options."""
        return next(path for path, (kind, _) in self.folders.items() if kind == "data")

    @property
    def is_protected(self) -> bool:
        """Whether the app runs in protection mode.

        That is on by default. Users only turn it off for an app that can't work with it.
        """
        return not any(
            self.cleaned.get(name) for name in ("docker_api", "full_access", "host_pid")
        )

    @property
    def maps(self) -> dict[str, bool]:
        """The folders that are mapped, and whether they can be written to."""
        return {path: writable for path, (_, writable) in self.folders.items()}
