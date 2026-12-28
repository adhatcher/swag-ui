"""Read-only access to the allowlisted SWAG proxy directory."""

import hashlib
import os
import re
import stat
from pathlib import Path

MAX_CONFIG_BYTES = 1024 * 1024
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.conf$")
SAMPLE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.subdomain\.conf\.sample$")
# The base_hash of a draft for a file that does not exist yet.
NEW_FILE = ""
# Only this kind of file can be created, because SWAG loads it.
NEW_FILE_SUFFIX = ".subdomain.conf"


class InvalidProxyFile(ValueError):
    pass


def valid_name(name: str, pattern: re.Pattern = NAME_PATTERN) -> str:
    if not pattern.fullmatch(name) or name in {".", ".."}:
        raise InvalidProxyFile("Only direct .conf files can be opened")
    return name


def proxy_path(proxy_dir: Path, name: str, pattern: re.Pattern = NAME_PATTERN) -> Path:
    """Return the direct child of ``proxy_dir`` named ``name``.

    The returned path is built from the directory listing, never from the caller's
    string, so request input cannot shape a filesystem path.
    """
    valid_name(name, pattern)
    for entry in os.listdir(proxy_dir):
        if entry == name:
            return proxy_dir / entry
    raise FileNotFoundError("Proxy file not found")


def entry_exists(proxy_dir: Path, name: str) -> bool:
    """Report any directory entry named ``name``, even a folder or a broken symlink."""
    return name in os.listdir(proxy_dir)


def read_regular(path: Path, flags: int) -> str:
    """Read a regular UTF-8 file of limited size, opened with the extra ``flags``."""
    fd = os.open(path, os.O_RDONLY | flags)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_CONFIG_BYTES:
            raise InvalidProxyFile("Proxy file is not a supported regular file")
        content = os.read(fd, MAX_CONFIG_BYTES + 1)
        if len(content) > MAX_CONFIG_BYTES:
            raise InvalidProxyFile("Proxy file exceeds size limit")
    finally:
        os.close(fd)
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidProxyFile("Proxy file is not UTF-8") from exc


def read_text(directory: Path, name: str, pattern: re.Pattern) -> str:
    """Read a listed regular UTF-8 file of limited size, never through a symlink."""
    return read_regular(proxy_path(directory, name, pattern), os.O_NOFOLLOW)


def read_proxy(proxy_dir: Path, name: str) -> tuple[str, str]:
    text = read_text(proxy_dir, name, NAME_PATTERN)
    # Strict UTF-8 round-trips exactly, so this is the hash of the bytes on disk.
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def list_proxies(proxy_dir: Path) -> list[str]:
    names: list[str] = []
    for entry in proxy_dir.iterdir():
        if NAME_PATTERN.fullmatch(entry.name) and not entry.is_symlink() and entry.is_file():
            names.append(entry.name)
    return sorted(names)
