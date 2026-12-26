"""Fixed SWAG operations: activate a proxy file and report SWAG status.

Every Docker call targets the configured SWAG (or Tailscale) container with a fixed
command; request input never shapes a command. The path of an existing file comes from
the folder's listing. A new file's name comes from the request, after validation.
"""

import json
import logging
import os
import re
import stat
import tempfile
import threading
import uuid
from pathlib import Path

import docker
from cryptography import x509

from backend.app.files import (
    MAX_CONFIG_BYTES,
    NEW_FILE,
    NEW_FILE_SUFFIX,
    InvalidProxyFile,
    entry_exists,
    proxy_path,
    read_proxy,
    valid_name,
)
from backend.app.proxyconf import server_names

logger = logging.getLogger(__name__)

lock = threading.Lock()

# Seconds docker-py waits for each Docker API call (its default is 60).
DOCKER_TIMEOUT = 30

# How much of a command's output, counted from its end, goes into a message.
OUTPUT_TAIL = 3000

# nginx only warns about a name it already has, and still exits 0.
NAME_CONFLICT = re.compile(r'conflicting server name "([^"\n]*)" on ')


def docker_client():
    return docker.from_env(timeout=DOCKER_TIMEOUT)


def _auto_reload(container) -> str:
    container.reload()
    values = container.attrs.get("Config", {}).get("Env", [])
    matches = [
        value.partition("=")[2].lower() for value in values if value.startswith("SWAG_AUTORELOAD=")
    ]
    return matches[-1] if matches else "unknown"


def _exec(container, args: list[str], *, tail_limit: int | None = OUTPUT_TAIL) -> tuple[int, str]:
    result = container.exec_run(args, demux=False)
    output = (
        result.output.decode("utf-8", "replace")
        if isinstance(result.output, bytes)
        else str(result.output)
    )
    return result.exit_code, output[-tail_limit:] if tail_limit is not None else output


def _folder_preflight(directory: Path) -> str | None:
    """Explain why this process cannot write in ``directory``, or return None."""
    if not os.access(directory, os.W_OK):
        return (
            f"Proxy folder is not writable by this container (uid {os.geteuid()}); "
            "check the container user"
        )
    return None


def _writable_preflight(path: Path) -> str | None:
    """Explain why this process cannot safely replace ``path``, or return None."""
    if problem := _folder_preflight(path.parent):
        return problem
    euid = os.geteuid()
    owner = os.stat(path, follow_symlinks=False).st_uid
    if euid != 0 and owner != euid:
        return (
            f"{path.name} is owned by uid {owner}, not this container's uid {euid}; "
            "fix its owner before applying"
        )
    return None


def _fsync_directory(directory: Path) -> None:
    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _write_atomic(path: Path, content: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=".swag-ui-", dir=path.parent)
    try:
        original = os.stat(path, follow_symlinks=False)
        os.fchmod(fd, stat.S_IMODE(original.st_mode))
        if (original.st_uid, original.st_gid) != (os.geteuid(), os.getegid()):
            try:
                os.fchown(fd, original.st_uid, original.st_gid)
            except PermissionError:
                logger.warning("Could not keep the original owner of %s", path.name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        _fsync_directory(path.parent)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _test_and_reload(container) -> tuple[str | None, str]:
    """Test the configuration, then reload; return the failed step (if any) and its output."""
    code, output = _exec(container, ["nginx", "-t"])
    if code != 0:
        return "test", output
    code, output = _exec(container, ["nginx", "-s", "reload"])
    return ("reload" if code != 0 else None), output


def _reload_requested() -> dict:
    return {
        "status": "reload_requested",
        "message": (
            "Nginx accepted the reload signal. Verify the service before relying on the new route."
        ),
    }


def _holds(path: Path, content: bytes) -> bool:
    """Report whether ``path`` is a regular file holding exactly ``content``."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(len(content) + 1) == content


def _remove_if_unchanged(path: Path, written: bytes) -> tuple[bool, str]:
    """Remove a new file, but only while it holds exactly what this activation wrote.

    Return whether the folder is in a known state, and what to tell the user.
    """
    try:
        if not _holds(path, written):
            return True, f"{path.name} was changed by someone else, so it was left in place."
        # Nothing can compare and unlink in one step, so a change made since the check is lost.
        os.unlink(path)
    except FileNotFoundError:
        return True, f"The new file {path.name} is no longer there."
    except OSError as exc:
        logger.error("Could not remove a new proxy file: %s", type(exc).__name__)
        return False, f"Could not remove {path.name}; check it on the server before another apply."
    try:
        _fsync_directory(path.parent)
    except OSError as exc:
        logger.warning("Could not sync the proxy folder: %s", type(exc).__name__)
    return True, f"The new file {path.name} was removed."


def _create_file(path: Path, content: bytes) -> dict | None:
    """Create ``path`` without ever overwriting; return None, or the failure to report."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        return {"status": "conflict", "message": f"{path.name} already exists"}
    except OSError as exc:
        logger.error("Could not create a proxy file: %s", type(exc).__name__)
        return {
            "status": "blocked",
            "message": (
                f"Could not create {path.name}; nothing was changed. "
                "Check the free space and permissions of the proxy folder."
            ),
        }
    written = 0
    try:
        try:
            os.fchmod(fd, 0o644)  # the umask must not narrow it
            while written < len(content):
                written += os.write(fd, content[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(path.parent)
    except OSError as exc:
        logger.error("Could not write a new proxy file: %s", type(exc).__name__)
        known, note = _remove_if_unchanged(path, content[:written])
        removed = known and not os.path.lexists(path)
        return {
            "status": "blocked" if removed else "active_state_uncertain",
            "message": f"Could not write {path.name}. {note}",
        }
    return None


def _taken_names(candidate: bytes, output: str) -> str | None:
    """Explain which of the new file's own names nginx reported as conflicting, if any."""
    names = server_names(candidate.decode("utf-8"))
    conflicts = {name.lower() for name in NAME_CONFLICT.findall(output)}
    taken = sorted(conflicts.intersection(names))
    if not taken:
        return None
    listed = ", ".join(taken)
    if any(names.count(name) > 1 for name in taken):
        return (
            f"This file names {listed} more than once, "
            "or another loaded configuration already serves it."
        )
    return f"Another loaded configuration already serves {listed}."


def _after_reload_attempt(path: Path) -> str:
    """Say what SWAG may be doing with a new file once a reload was at least attempted."""
    if os.path.lexists(path):
        return "SWAG may already be serving it, and a reload will load it."
    return "SWAG may still be serving it until it is reloaded. Reload or restart SWAG to be sure."


def _activate_new(container, path: Path, candidate: bytes) -> dict:
    """Create a proxy file and load it, removing it again if SWAG does not accept it."""
    if problem := _folder_preflight(path.parent):
        return {"status": "blocked", "message": problem}
    if failure := _create_file(path, candidate):
        return failure
    reload_attempted = False
    try:
        # The whole output, so that a warning about a taken name is never cut off.
        code, output = _exec(container, ["nginx", "-t"], tail_limit=None)
        problem = output[-OUTPUT_TAIL:] if code != 0 else _taken_names(candidate, output)
        if problem is None:
            reload_attempted = True
            code, _ = _exec(container, ["nginx", "-s", "reload"])
            if code == 0:
                return _reload_requested()
        failure = "Reload failed."
    except (OSError, docker.errors.DockerException) as exc:
        logger.error("Activation failed: %s", type(exc).__name__)
        problem, failure = None, "Activation failed."
    known, note = _remove_if_unchanged(path, candidate)
    if problem is not None:
        return {
            "status": "validation_failed" if known else "active_state_uncertain",
            "message": f"{problem}\n{note}",
        }
    if reload_attempted:
        # nginx may have loaded the file before the failure.
        note = f"{note} {_after_reload_attempt(path)}"
    return {
        "status": "active_state_uncertain",
        "message": f"{failure} {note} Inspect SWAG before another apply.",
    }


def activate(
    name: str,
    content: str,
    base_hash: str,
    *,
    proxy_dir: Path,
    backup_dir: Path,
    swag_name: str,
    client=None,
) -> dict:
    try:
        valid_name(name)
    except InvalidProxyFile:
        return {"status": "rejected", "message": "Only direct .conf files can be activated"}
    is_new = base_hash == NEW_FILE
    if is_new and not name.endswith(NEW_FILE_SUFFIX):
        return {
            "status": "rejected",
            "message": f"A new file's name must end in {NEW_FILE_SUFFIX}",
        }
    candidate = content.encode("utf-8")
    if len(candidate) > MAX_CONFIG_BYTES:
        return {"status": "rejected", "message": "Draft exceeds size limit"}
    with lock:
        try:
            client = client or docker_client()
            container = client.containers.get(swag_name)
            if _auto_reload(container) != "false":
                return {"status": "blocked", "message": "SWAG_AUTORELOAD must be explicitly false"}
            if is_new:
                exists = entry_exists(proxy_dir, name)
            else:
                path = proxy_path(proxy_dir, name)
                original, digest = read_proxy(proxy_dir, path.name)
        except (docker.errors.DockerException, OSError, InvalidProxyFile) as exc:
            logger.warning("Activation preflight failed: %s", type(exc).__name__)
            return {"status": "blocked", "message": "SWAG preflight unavailable"}
        if is_new:
            if exists:
                return {"status": "conflict", "message": f"{name} already exists"}
            return _activate_new(container, proxy_dir / name, candidate)
        if digest != base_hash:
            return {"status": "conflict", "message": "Proxy changed since draft was created"}
        try:
            problem = _writable_preflight(path)
        except OSError as exc:
            logger.warning("Write preflight failed: %s", type(exc).__name__)
            problem = "Could not check write access to the proxy file"
        if problem:
            return {"status": "blocked", "message": problem}
        try:
            backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(backup_dir, 0o700)
            backup = backup_dir / f"{uuid.uuid4().hex}-{path.name}"
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(original.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            logger.error("Backup failed: %s", type(exc).__name__)
            return {"status": "blocked", "message": "Could not secure a backup before activation"}
        try:
            _write_atomic(path, candidate)
            failed, output = _test_and_reload(container)
            if failed == "test":
                _write_atomic(path, original.encode("utf-8"))
                return {"status": "validation_failed", "message": output}
            if failed == "reload":
                _write_atomic(path, original.encode("utf-8"))
                return {
                    "status": "active_state_uncertain",
                    "message": (
                        "Reload failed; original file restored. Inspect SWAG before another apply."
                    ),
                }
            return _reload_requested()
        except (OSError, docker.errors.DockerException) as exc:
            logger.error("Activation failed: %s", type(exc).__name__)
            try:
                _write_atomic(path, original.encode("utf-8"))
            except OSError:
                logger.exception("Could not restore proxy file")
            return {
                "status": "active_state_uncertain",
                "message": "Activation failed; inspect the proxy file and SWAG state.",
            }


def certificate_metadata(cert_dir: Path) -> list[dict]:
    output = []
    try:
        directories = [entry for entry in cert_dir.iterdir() if entry.is_dir()]
    except OSError:
        return output
    for directory in directories:
        certificate = directory / "cert.pem"
        try:
            cert = x509.load_pem_x509_certificate(certificate.read_bytes())
        except PermissionError:
            # The certificate exists but this container's user cannot read it.
            logger.warning("Certificate for %s is not readable", directory.name)
            output.append({"name": directory.name, "expires_at": None})
            continue
        except (OSError, ValueError):
            continue
        output.append({"name": directory.name, "expires_at": cert.not_valid_after_utc.isoformat()})
    return sorted(output, key=lambda item: item["name"])


def tailscale_status(client, tailscale_name: str | None) -> dict:
    if not tailscale_name:
        return {"state": "unconfigured"}
    try:
        container = client.containers.get(tailscale_name)
        code, output = _exec(container, ["tailscale", "status", "--json"], tail_limit=None)
        if code != 0:
            return {"state": "unavailable"}
        payload = json.loads(output)
        self_status = payload.get("Self", {})
        return {"state": "online" if self_status.get("Online") else "offline"}
    except (docker.errors.DockerException, OSError, ValueError, KeyError):
        # docker-py raises requests' OSError subclasses for timeouts and lost connections.
        return {"state": "unavailable"}


def included_proxy_names(container) -> list[str] | None:
    """Return only loaded proxy file names; discard Nginx's config dump."""
    result = container.exec_run(["nginx", "-T"], demux=False)
    if result.exit_code != 0 or not isinstance(result.output, bytes):
        return None
    names = set()
    pattern = re.compile(rb"^# configuration file /config/nginx/proxy-confs/([^/:]+\.conf):$")
    for line in result.output.splitlines():
        match = pattern.fullmatch(line)
        if match:
            name = match.group(1).decode("ascii", "ignore")
            try:
                names.add(valid_name(name))
            except InvalidProxyFile:
                pass
    return sorted(names)


def status(*, swag_name: str, tailscale_name: str | None, cert_dir: Path, client=None) -> dict:
    try:
        client = client or docker_client()
        container = client.containers.get(swag_name)
        container.reload()
        state = container.attrs.get("State", {}).get("Status", "unknown")
        auto_reload = _auto_reload(container)
        tailscale = tailscale_status(client, tailscale_name)
        included = included_proxy_names(container)
    except (docker.errors.DockerException, OSError):
        # docker-py raises requests' OSError subclasses for timeouts and lost connections.
        state, auto_reload, tailscale, included = (
            "unavailable",
            "unknown",
            {"state": "unavailable"},
            None,
        )
    return {
        "swag": {"state": state, "auto_reload": auto_reload},
        "tailscale": tailscale,
        "certificates": certificate_metadata(cert_dir),
        "included_proxies": included,
    }
