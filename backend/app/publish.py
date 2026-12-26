"""Work out how to publish a Docker container, through SWAG or a Tailscale Service.

Docker is only read. Request input is never passed to it: a container is looked up
by the name in Docker's own list. Container environment variables are never
returned or logged.
"""

import difflib
import ipaddress
import os
from dataclasses import dataclass

import docker

from .files import SAMPLE_PATTERN, InvalidProxyFile, read_text
from .proxyconf import Route, Sample, normalise_subdomain, parse_sample, render, serving_file
from .settings import Settings

# Values Docker reports, compared against; nothing here listens on them.
ALL_INTERFACES = ("", "0.0.0.0", "::")  # nosec B104
# Container names do not resolve on these, so they never count as shared with SWAG.
BUILT_IN_NETWORKS = {"bridge", "host", "none"}
NEEDS_SERVER_ADDRESS = (
    "Set SWAG_UI_SERVER_ADDRESS so SWAG can reach published ports and host networking. "
    "You can also type an address and port."
)


class ContainerNotFound(LookupError):
    def __init__(self, name: str, suggestions: list[str]):
        super().__init__(f"No container is named {name}")
        self.suggestions = suggestions


class PublishError(ValueError):
    pass


@dataclass(frozen=True)
class PublishRequest:
    subdomain: str
    container: str
    access: str
    port: int | None = None
    protocol: str | None = None
    address: str | None = None


@dataclass(frozen=True)
class Reach:
    """How the container's ports can be reached for the chosen access.

    ``direct`` is an address that reaches every port under its own number. Without
    it, only the published ports in ``mapped`` can be reached.
    """

    known: set[int]
    why: str
    direct: str | None = None
    mapped: dict[int, tuple[str, int]] | None = None

    def usable(self) -> list[int]:
        return sorted(self.known if self.direct else self.mapped or {})

    def target(self, port: int) -> tuple[str, int] | None:
        return (self.direct, port) if self.direct else (self.mapped or {}).get(port)


def list_containers(client, swag_name: str) -> list[dict]:
    """Name, state and image of every container except SWAG, sorted by name."""
    found = []
    for entry in client.api.containers(all=True):
        # Extra names with a second slash are link aliases.
        name = next(value[1:] for value in entry["Names"] if value.count("/") == 1)
        if name.lower() != swag_name.lower():
            found.append({"name": name, "state": entry["State"], "image": entry["Image"]})
    return sorted(found, key=lambda item: item["name"].lower())


def _suggestions(wanted: str, names: list[str]) -> list[str]:
    by_lower = {name.lower(): name for name in names}
    wanted = wanted.lower()
    close = difflib.get_close_matches(wanted, by_lower, n=5)
    partial = [name for name in by_lower if wanted in name or name in wanted]
    return [by_lower[name] for name in dict.fromkeys(close + partial)][:5]


def _inspect(client, wanted: str, swag_name: str) -> tuple[str, dict]:
    """Return Docker's spelling of the requested container and its details."""
    if not wanted:
        raise PublishError("Enter a container name.")
    if wanted.lower() == swag_name.lower():
        raise PublishError("SWAG itself cannot be published this way.")
    names = [item["name"] for item in list_containers(client, swag_name)]
    matches = [name for name in names if name.lower() == wanted.lower()]
    if matches:
        name = wanted if wanted in matches else matches[0]
        try:
            return name, client.containers.get(name).attrs
        except docker.errors.NotFound:
            pass
    raise ContainerNotFound(wanted, _suggestions(wanted, names))


def _container_ports(attrs: dict) -> dict[int, list[tuple[str, int]]]:
    """Map each of the container's TCP ports to its published (host IP, host port) pairs."""
    configured = attrs["HostConfig"].get("PortBindings") or {}
    live = attrs["NetworkSettings"].get("Ports") or {}
    exposed = attrs["Config"].get("ExposedPorts") or {}
    ports = {}
    for key in {*exposed, *configured, *live}:
        number, _, kind = key.partition("/")
        if kind != "tcp":
            continue
        # Live values hold the ports Docker assigned; stopped containers have none.
        ports[int(number)] = [
            (item.get("HostIp") or "", int(item["HostPort"]))
            for item in live.get(key) or configured.get(key) or []
            if (item.get("HostPort") or "").isdigit() and int(item["HostPort"])
        ]
    return ports


def _published(
    bindings: list[tuple[str, int]], public: bool, server_address: str | None
) -> tuple[str, int] | None:
    """Pick the address and host port to use for one container port, if any will do."""
    everywhere, loopback, specific = [], [], []
    for ip, port in bindings:
        if ip in ALL_INTERFACES:
            everywhere.append((server_address if public else "127.0.0.1", port))
        elif ipaddress.ip_address(ip).is_loopback:
            loopback.append((ip, port))
        else:
            specific.append((ip, port))
    # SWAG is another container, so the server's loopback is out of its reach.
    choices = everywhere + specific if public else everywhere + loopback + specific
    return next((choice for choice in choices if choice[0]), None)


def _shares_network(attrs: dict, client, swag_name: str) -> bool:
    swag = client.containers.get(swag_name).attrs
    if swag["HostConfig"].get("NetworkMode") == "host":
        return False
    mine = set(attrs["NetworkSettings"].get("Networks") or {})
    theirs = set(swag["NetworkSettings"].get("Networks") or {})
    return bool((mine & theirs) - BUILT_IN_NETWORKS)


def _reach(
    name: str, attrs: dict, *, public: bool, settings: Settings, client
) -> tuple[Reach | None, str]:
    """Return how to reach the container, or ``None`` and why it cannot be reached."""
    mode = attrs["HostConfig"].get("NetworkMode") or ""
    ports = _container_ports(attrs)
    known = set(ports)
    if mode.startswith("container:"):
        return None, (
            "This container uses another container's network, "
            "so Docker does not show how to reach it."
        )
    if mode == "none":
        return None, "This container has no network."
    if mode == "host":
        if not public:
            why = "The container uses host networking, so Tailscale uses its own port."
            return Reach(known, why, direct="127.0.0.1"), ""
        if not settings.server_address:
            return None, NEEDS_SERVER_ADDRESS
        why = "The container uses host networking, so SWAG uses the server address."
        return Reach(known, why, direct=settings.server_address), ""
    if public and _shares_network(attrs, client, settings.swag_container_name):
        why = "SWAG shares a network with this container, so it uses the container's name."
        return Reach(known, why, direct=name), ""
    mapped = {}
    for port, bindings in ports.items():
        if target := _published(bindings, public, settings.server_address):
            mapped[port] = target
    if mapped:
        why = (
            "SWAG shares no network with this container, so it uses the published port."
            if public
            else "Tailscale runs on the server, so it uses the published port."
        )
        return Reach(known, why, mapped=mapped), ""
    if not public:
        return None, ("Tailscale needs a published port. Publish one in the container's template.")
    bound = [ip for bindings in ports.values() for ip, _ in bindings]
    if not settings.server_address and any(ip in ALL_INTERFACES for ip in bound):
        return None, NEEDS_SERVER_ADDRESS
    if bound:
        return None, (
            "The port is published only on 127.0.0.1 or another loopback address, "
            "which SWAG cannot reach."
        )
    return None, (
        "SWAG shares no network with this container and no port is published. "
        "Publish a port in its template, or type an address and port."
    )


def _find_sample(
    settings: Settings, name: str, image: str
) -> tuple[str | None, Sample | None, str]:
    """Return the first usable sample for the container, and any unusable one passed over."""
    image_name = image.split("@")[0].rsplit("/", 1)[-1].split(":")[0]
    entries = {entry.lower(): entry for entry in sorted(os.listdir(settings.proxy_dir))}
    unusable = ""
    for key in dict.fromkeys((name.lower(), image_name.lower())):
        file_name = entries.get(f"{key}.subdomain.conf.sample")
        if not file_name:
            continue
        try:
            sample = parse_sample(read_text(settings.proxy_dir, file_name, SAMPLE_PATTERN))
        except (OSError, InvalidProxyFile):
            sample = None
        if sample:
            return file_name, sample, ""
        unusable = unusable or file_name
    return None, None, unusable


def _check_name_is_free(settings: Settings, subdomain: str) -> None:
    file_name = f"{subdomain}.subdomain.conf"
    # The listing also catches folders and broken links, which serving_file skips.
    if file_name in os.listdir(settings.proxy_dir):
        raise PublishError(f"{file_name} already exists.")
    if other := serving_file(settings.proxy_dir, subdomain, settings.domain):
        raise PublishError(f"{other} already serves {subdomain}.{settings.domain}.")


def _validated(request: PublishRequest, settings: Settings) -> str:
    """Check the request and return the subdomain label."""
    if request.access not in ("public", "private"):
        raise PublishError("Access must be public or private.")
    if request.port is not None and not 1 <= request.port <= 65535:
        raise PublishError("Port must be between 1 and 65535.")
    if request.protocol not in (None, "", "http", "https"):
        raise PublishError("Protocol must be http or https.")
    try:
        subdomain = normalise_subdomain(request.subdomain, settings.domain)
    except ValueError as exc:
        raise PublishError(str(exc)) from exc
    if request.access == "public":
        if not settings.domain:
            raise PublishError("Set SWAG_UI_DOMAIN to publish a public service.")
        _check_name_is_free(settings, subdomain)
    return subdomain


def plan(request: PublishRequest, *, settings: Settings, client) -> dict:
    """Decide the route for a new service and build what the user needs to publish it."""
    subdomain = _validated(request, settings)
    public = request.access == "public"
    name, attrs = _inspect(client, request.container.strip(), settings.swag_container_name)
    file_name, sample, unusable = _find_sample(settings, name, attrs["Config"]["Image"])
    note = None
    if unusable and not sample:
        note = f"The sample {unusable} could not be used, " + (
            "so the standard layout is used." if public else "so check the protocol and port."
        )
    host = (
        f"{subdomain}.{settings.domain}"
        if public
        else f"{subdomain}.{settings.tailnet or '<your tailnet>'}"
    )
    result = {
        "status": "unreachable",
        "access": request.access,
        "subdomain": subdomain,
        "url": f"https://{host}",
        "container": {"name": name, "state": attrs["State"]["Status"]},
        "ports": [],
        "route": None,
        "reason": "",
        "sample": file_name,
        "note": note,
    }
    protocol = request.protocol or (sample.protocol if sample else "http")

    # A typed address is only for SWAG; a private target always comes from Docker.
    address = (request.address or "").strip() if public else ""
    if address:
        if request.port is None:
            raise PublishError("Enter the port that goes with the address.")
        try:
            route = Route(protocol, address, request.port)
        except ValueError as exc:
            raise PublishError(f"{exc}.") from exc
        why = "Uses the address and port you typed."
    else:
        reach, problem = _reach(name, attrs, public=public, settings=settings, client=client)
        if reach is None:
            return result | {"reason": problem}
        result["ports"] = usable = reach.usable()
        sample_port = sample.port if sample and sample.port in reach.known else None
        if request.port is not None:
            port, chosen = request.port, "You chose the port."
        elif sample_port in usable:
            port, chosen = sample_port, "The port comes from the sample."
        elif sample_port is None and len(usable) == 1:
            port, chosen = usable[0], "It is the only TCP port."
        else:
            if sample_port is not None:
                reason = (
                    f"The sample uses port {sample_port}, which is not published. "
                    "Choose another port, or publish that one in the container's template."
                )
            elif usable:
                reason = "This container has several ports. Choose the one its web page uses."
            else:
                reason = "Docker lists no TCP port for this container. Enter the port."
            return result | {"status": "choose_port", "reason": reason}
        target = reach.target(port)
        if target is None:
            return result | {
                "reason": f"Port {port} is not published where it can be reached. "
                "Publish it in the container's template."
            }
        route = Route(protocol, *target)
        why = f"{reach.why} {chosen}"

    result |= {
        "status": "ready",
        "route": {"protocol": route.protocol, "address": route.address, "port": route.port},
        "reason": why,
    }
    if public:
        return result | {
            "name": f"{subdomain}.subdomain.conf",
            "content": render(host, route, sample),
        }
    # An https container's certificate will not match the loopback address.
    scheme = "https+insecure" if route.protocol == "https" else "http"
    target_host = f"[{route.address}]" if ":" in route.address else route.address
    return result | {
        "command": f"tailscale serve --service=svc:{subdomain} --https=443 "
        f"{scheme}://{target_host}:{route.port}",
        "undo": f"tailscale serve clear svc:{subdomain}",
    }
