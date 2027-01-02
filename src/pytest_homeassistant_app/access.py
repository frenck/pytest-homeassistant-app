"""What an app really has access to while it runs, as told by the kernel."""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import ip_address
from typing import TYPE_CHECKING

import pytest

from .docker import run_command

if TYPE_CHECKING:
    from collections.abc import Iterator

    from aiodocker.containers import DockerContainer

    from .app import App

# In the order of the bits that the kernel has for them
CAPABILITIES = [
    "CHOWN",
    "DAC_OVERRIDE",
    "DAC_READ_SEARCH",
    "FOWNER",
    "FSETID",
    "KILL",
    "SETGID",
    "SETUID",
    "SETPCAP",
    "LINUX_IMMUTABLE",
    "NET_BIND_SERVICE",
    "NET_BROADCAST",
    "NET_ADMIN",
    "NET_RAW",
    "IPC_LOCK",
    "IPC_OWNER",
    "SYS_MODULE",
    "SYS_RAWIO",
    "SYS_CHROOT",
    "SYS_PTRACE",
    "SYS_PACCT",
    "SYS_ADMIN",
    "SYS_BOOT",
    "SYS_NICE",
    "SYS_RESOURCE",
    "SYS_TIME",
    "SYS_TTY_CONFIG",
    "MKNOD",
    "LEASE",
    "AUDIT_WRITE",
    "AUDIT_CONTROL",
    "SETFCAP",
    "MAC_OVERRIDE",
    "MAC_ADMIN",
    "SYSLOG",
    "WAKE_ALARM",
    "BLOCK_SUSPEND",
    "AUDIT_READ",
    "PERFMON",
    "BPF",
    "CHECKPOINT_RESTORE",
]

NAMESPACES = ("ipc", "net", "pid", "uts")

# How the kernel writes the characters that would end a path in a list
ESCAPED = re.compile(r"\\([0-7]{3})")

# How the kernel writes this in the list of connections
LISTENING = {"tcp": "0A", "udp": "07"}
# And how many characters an address has there
IPV4, IPV6 = 8, 32

# Of the process itself, as the first one is not of the app if it sees all of the host
SCRIPT = """
for name in ipc net pid uts; do readlink "/proc/self/ns/${name}"; done
sed -n 's/^CapEff:[^0-9a-f]*//p' /proc/self/status
cat /proc/self/mountinfo
"""


@dataclass(frozen=True)
class Access:
    """What an app really has access to."""

    # What it's allowed to do, like `NET_ADMIN`
    capabilities: frozenset[str]
    # The folders and files that are mounted, and whether it can write to them
    mounts: dict[str, bool]
    # The kind of file system of these
    file_systems: dict[str, str]
    namespaces: dict[str, str]
    host_namespaces: dict[str, str] | None

    def _shares(self, name: str) -> bool:
        """Tell if the app shares something with the host."""
        if self.host_namespaces is None:
            pytest.skip("What an app shares with the host needs a real Supervisor")
        return self.namespaces[name] == self.host_namespaces[name]

    @property
    def host_network(self) -> bool:
        """Whether it uses the network of the host."""
        return self._shares("net")

    @property
    def host_pid(self) -> bool:
        """Whether it sees the processes of the host."""
        return self._shares("pid")

    @property
    def host_ipc(self) -> bool:
        """Whether it can communicate with processes of the host."""
        return self._shares("ipc")

    @property
    def host_uts(self) -> bool:
        """Whether it has the hostname of the host, and can change that."""
        return self._shares("uts")


async def read_access(
    container: DockerContainer, host: DockerContainer | None = None
) -> Access:
    """Look inside a container, and compare it to what is its host."""
    namespaces, mask, mounts = await _look_inside(container)
    host_namespaces = (await _look_inside(host))[0] if host else None
    writable = {}
    file_systems = {}
    for line in mounts:
        # The part after the dash is about the file system itself
        fields, _, system = line.partition(" - ")
        _, _, _, _, path, options, *_ = fields.split(" ")
        # The kernel writes a space as \040, and some others as well
        path = ESCAPED.sub(lambda match: chr(int(match[1], 8)), path)
        kind, _, flags = system.split(" ", 2)
        writable[path] = "ro" not in {*options.split(","), *flags.split(",")}
        file_systems[path] = kind
    return Access(
        capabilities=frozenset(
            name for bit, name in enumerate(CAPABILITIES) if mask >> bit & 1
        ),
        mounts=writable,
        file_systems=file_systems,
        namespaces=namespaces,
        host_namespaces=host_namespaces,
    )


async def find_listening_ports(
    container: DockerContainer, protocol: str = "tcp"
) -> dict[int, bool]:
    """Return the ports that something in a container listens on.

    And for each of them, whether others can reach it, not only the app itself.
    """
    # The second one is not there without IPv6
    command = ["cat", f"/proc/net/{protocol}", f"/proc/net/{protocol}6"]
    _, output = await run_command(container, command)
    ports: dict[int, bool] = {}
    for address, port in _find_listening(output, protocol):
        ports[port] = ports.get(port, False) or not _is_loopback(address)
    return ports


async def find_ipv4_only_ports(container: DockerContainer) -> set[int]:
    """Return the TCP ports that others can use with IPv4, but not with IPv6.

    There are none if the container has no IPv6 itself. A port of only one network doesn't
    count either, as that is a choice.
    """
    _, interfaces = await run_command(container, ["cat", "/proc/net/if_inet6"])
    # Each line starts with an address, and it's an error if there is no such file
    if not re.match(r"[0-9a-f]{32} ", interfaces):
        return set()
    _, output = await run_command(container, ["cat", "/proc/net/tcp", "/proc/net/tcp6"])
    ports: dict[int, set[int]] = {IPV4: set(), IPV6: set()}
    for address, port in _find_listening(output, "tcp"):
        # Only zeros is every address. With IPv6, that is for IPv4 as well.
        if not address.strip("0"):
            ports[len(address)].add(port)
    return ports[IPV4] - ports[IPV6]


def _find_listening(output: str, protocol: str) -> Iterator[tuple[str, int]]:
    """Read which addresses and ports something listens on, from the files of the kernel."""
    for line in output.splitlines():
        # Like: 0: 00000000:0050 00000000:0000 0A
        fields = line.split()
        if len(fields) > 3 and fields[3] == LISTENING[protocol]:
            address, _, port = fields[1].partition(":")
            yield address, int(port, 16)


def _is_loopback(address: str) -> bool:
    """Tell if an address is only for the app itself, as the kernel writes it.

    That is in groups of 4 bytes, each of them backwards: 0100007F is 127.0.0.1.
    """
    groups = [address[start : start + 8] for start in range(0, len(address), 8)]
    return ip_address(b"".join(bytes.fromhex(x)[::-1] for x in groups)).is_loopback


async def _look_inside(
    container: DockerContainer,
) -> tuple[dict[str, str], int, list[str]]:
    """Return the namespaces, capabilities and mounts of a container."""
    exit_code, output = await run_command(container, ["sh", "-c", SCRIPT])
    lines = output.splitlines()
    if exit_code or len(lines) <= len(NAMESPACES):
        pytest.fail(f"Can't look inside the app, which needs a shell:\n{output}")
    count = len(NAMESPACES)
    namespaces = dict(zip(NAMESPACES, lines[:count], strict=True))
    return namespaces, int(lines[count], 16), lines[count + 1 :]


async def check_access(app: App) -> None:
    """Check that the app really has what it asks for in its configuration.

    That is the network, processes and more of the host, the privileges, and the
    folders. With the simulated Supervisor, what it shares with the host is not checked.
    """
    access = await app.access()
    config = app.config.cleaned
    problems = []

    if access.host_namespaces is not None:
        for name in ("host_network", "host_pid", "host_ipc", "host_uts"):
            asked = bool(config.get(name))
            if asked and not getattr(access, name):
                problems.append(f"it does not have {name}")
            elif not asked and getattr(access, name):
                problems.append(f"it has {name} without asking for it")

    missing = set(config.get("privileged") or []) - access.capabilities
    problems += [f"it is not allowed to {name}" for name in sorted(missing)]

    for path, writable in app.config.maps.items():
        if path not in access.mounts:
            problems.append(f"{path} is not there")
        elif writable and not access.mounts[path]:
            problems.append(f"it can't write to {path}")
        elif access.mounts[path] and not writable:
            problems.append(f"it can write to {path}")

    if config.get("tmpfs") and access.file_systems.get("/tmp") != "tmpfs":  # noqa: S108
        problems.append("its temporary folder is not in memory")

    if problems:
        pytest.fail(
            "The app does not have what it asks for:\n" + "\n".join(problems),
            pytrace=False,
        )


# Ask for an address, and write down the status. It's 0 if nothing answers.
ASK = """
import socket, ssl, sys, urllib.error, urllib.parse, urllib.request
url = sys.argv[1]
context = ssl._create_unverified_context()
try:
    if url.startswith("tcp:"):
        parts = urllib.parse.urlsplit(url)
        socket.create_connection((parts.hostname, parts.port), 10).close()
        print(200)
    else:
        print(urllib.request.urlopen(url, timeout=10, context=context).status)
except urllib.error.HTTPError as err:
    print(err.code)
except Exception:
    print(0)
"""


async def _ask(container: DockerContainer, url: str) -> int:
    """Return the status that a container gets from an app."""
    exit_code, output = await run_command(container, ["python3", "-c", ASK, url])
    if exit_code:
        pytest.fail(f"Can't ask for {url}:\n{output}")
    return int(output)


async def check_watchdog(app: App) -> None:
    """Check that the Supervisor sees that the app works, with its `watchdog`.

    Otherwise, it would restart the app again and again for users who turned that on.
    """
    watchdog = app.config.watchdog
    if not watchdog:
        pytest.fail("The config.yaml of this app does not have a `watchdog`")
    scheme = watchdog.scheme
    if not scheme:
        scheme = "https" if app.options.get(watchdog.ssl_option or "") else "http"
    port = app.control.find_port_inside(watchdog.port)
    url = f"{scheme}://{await app.control.find_address()}:{port}{watchdog.path}"
    async with app.control.act_as_supervisor() as container:
        status = await _ask(container, url)
    if not 200 <= status < 300:
        answer = f"gives {status}" if status else "does not answer"
        pytest.fail(
            f"The Supervisor would restart the app, as its watchdog {url} {answer}",
            pytrace=False,
        )


async def check_ingress_port(app: App) -> None:
    """Check that the port for Ingress only answers Home Assistant.

    Ingress takes care of the login, so anyone who can go around that gets in without one.
    That are the other apps, and everyone in the house if it uses the network of the host.
    """
    if not app.config.ingress:
        pytest.fail("This app does not have Ingress")
    port = await app.control.find_ingress_port()
    url = f"http://{await app.control.find_address()}:{port}{app.config.ingress_entry}"
    async with app.control.act_as_other() as container:
        status = await _ask(container, url)
    if 200 <= status < 400:
        pytest.fail(
            f"The port for Ingress also answers others than Home Assistant: {url} gives"
            f" {status}. Only allow 172.30.32.2 there, unless it asks for a login.",
            pytrace=False,
        )
