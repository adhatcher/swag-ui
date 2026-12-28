"""Text of SWAG proxy files: the standard layout, SWAG samples and hostname conflicts."""

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .files import InvalidProxyFile, read_regular

LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOSTNAME = re.compile(rf"(?=.{{1,253}}$){LABEL}(?:\.{LABEL})*")
# Looser than a hostname: Docker container names may contain underscores.
UPSTREAM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}")
SUBDOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SAMPLE_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+\.\*")
LOADED_SUFFIXES = (".subdomain.conf", ".subfolder.conf")

# Anchored to the start of a line, so commented-out directives never match.
SERVER_NAME_LINE = re.compile(r"^([ \t]*server_name[ \t]+)([^;#]+?)(?=[ \t]*;)", re.MULTILINE)
UPSTREAM_LINE = {
    key: re.compile(
        rf"^([ \t]*set[ \t]+\$upstream_{key}[ \t]+)([^;#\n]+?)(?=[ \t]*;)", re.MULTILINE
    )
    for key in ("app", "port", "proto")
}
# Any server_name directive, including several on a line or one split over lines.
SERVER_NAMES = re.compile(r"(?<![\w$])server_name\s+([^;]*);")

STANDARD_LAYOUT = """server {{
    listen 443 ssl;
    listen [::]:443 ssl;

    server_name {host};

    include /config/nginx/ssl.conf;

    client_max_body_size 0;

    location / {{
        include /config/nginx/proxy.conf;
        include /config/nginx/resolver.conf;
        set $upstream_app {app};
        set $upstream_port {port};
        set $upstream_proto {proto};
        proxy_pass $upstream_proto://$upstream_app:$upstream_port;
    }}
}}
"""


def is_hostname(value: str) -> bool:
    return HOSTNAME.fullmatch(value) is not None


def _is_ip(value: str) -> bool:
    # A zone ID ("%...") may hold any text, so it is never accepted.
    if "%" in value:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def is_address(value: str) -> bool:
    return is_hostname(value) or _is_ip(value)


@dataclass(frozen=True)
class Route:
    protocol: str
    address: str
    port: int

    def __post_init__(self) -> None:
        if self.protocol not in ("http", "https"):
            raise ValueError("Protocol must be http or https")
        if not (UPSTREAM_NAME.fullmatch(self.address) or _is_ip(self.address)):
            raise ValueError("Address must be a hostname, container name or IP address")
        if not 1 <= self.port <= 65535:
            raise ValueError("Port must be between 1 and 65535")


@dataclass(frozen=True)
class Sample:
    text: str
    protocol: str
    port: int


def normalise_subdomain(value: str, domain: str | None) -> str:
    label = value.strip().lower()
    if domain:
        label = label.removesuffix(f".{domain.lower()}")
    if not SUBDOMAIN.fullmatch(label):
        raise ValueError("Subdomain must be one DNS label: letters, digits and inner hyphens")
    return label


def _sample_names(text: str) -> set[str]:
    """The names a sample answers to, leaving out regex and leading-wildcard names."""
    return {
        name
        for match in SERVER_NAME_LINE.finditer(text)
        for name in match[2].split()
        if not name.startswith(("~", '"~', "*."))
    }


def parse_sample(text: str) -> Sample | None:
    """Return the sample's route defaults, or ``None`` if it cannot be filled in safely."""
    names = _sample_names(text)
    if len(names) != 1 or not SAMPLE_SERVER_NAME.fullmatch(names.pop()):
        return None
    values: dict[str, str] = {}
    for key, pattern in UPSTREAM_LINE.items():
        found = {match[2] for match in pattern.finditer(text)}
        if len(found) != 1:
            return None
        values[key] = found.pop()
    if not re.fullmatch(r"[0-9]{1,5}", values["port"]):
        return None
    try:
        route = Route(values["proto"], values["app"], int(values["port"]))
    except ValueError:
        return None
    return Sample(text, route.protocol, route.port)


def render(host: str, route: Route, sample: Sample | None) -> str:
    if not is_hostname(host):
        raise ValueError("Host must be a hostname")
    # nginx needs brackets to tell an IPv6 address from the port that follows it.
    app = f"[{route.address}]" if ":" in route.address else route.address
    if sample is None:
        return STANDARD_LAYOUT.format(host=host, app=app, port=route.port, proto=route.protocol)
    (placeholder,) = _sample_names(sample.text)
    named = re.compile(rf"(?<!\S){re.escape(placeholder)}(?!\S)")
    text = SERVER_NAME_LINE.sub(lambda match: match[1] + named.sub(host, match[2]), sample.text)
    for key, value in (("app", app), ("port", str(route.port)), ("proto", route.protocol)):
        text = UPSTREAM_LINE[key].sub(lambda match, value=value: match[1] + value, text)
    return text


def server_names(text: str) -> list[str]:
    """Every name in the text's ``server_name`` directives, lowercased and without quotes."""
    return [
        name.strip("\"'")
        for match in SERVER_NAMES.finditer(re.sub(r"#.*", "", text))
        for name in match[1].lower().split()
    ]


def serving_file(proxy_dir: Path, subdomain: str, domain: str) -> tuple[str | None, list[str]]:
    """Name the file SWAG loads that already serves this hostname, if any.

    Also list the files SWAG loads that could not be read, so could not be checked.
    """
    wanted = {f"{subdomain}.*".lower(), f"{subdomain}.{domain}".lower()}
    serving, unchecked = None, []
    # Not list_proxies: nginx's include glob also loads symlinks and any other non-dot name.
    for name in sorted(os.listdir(proxy_dir)):
        if name.startswith(".") or not name.endswith(LOADED_SUFFIXES):
            continue
        try:
            # O_NONBLOCK: opening a FIFO must not wait for a writer.
            text = read_regular(proxy_dir / name, os.O_NONBLOCK)
        except (OSError, InvalidProxyFile):
            unchecked.append(name)
            continue
        if serving is None and wanted.intersection(server_names(text)):
            serving = name
    return serving, unchecked
