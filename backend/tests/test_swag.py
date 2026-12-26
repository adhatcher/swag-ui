import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app import swag
from backend.app.files import NEW_FILE, read_proxy

ORIGINAL = "server { listen 443; }\n"
CANDIDATE = "server { listen 80; }\n"


class FakeContainer:
    def __init__(
        self,
        *,
        auto_reload: str = "false",
        test_exit: int = 0,
        reload_exit: int = 0,
        test_output: bytes = b"test failed",
    ):
        self.attrs = {"Config": {"Env": [f"SWAG_AUTORELOAD={auto_reload}"]}}
        self.test_exit = test_exit
        self.reload_exit = reload_exit
        self.test_output = test_output
        self.commands: list[list[str]] = []

    def reload(self) -> None:
        pass

    def exec_run(self, args: list[str], demux: bool = False) -> SimpleNamespace:
        self.commands.append(args)
        if args == ["nginx", "-t"]:
            return SimpleNamespace(exit_code=self.test_exit, output=self.test_output)
        return SimpleNamespace(exit_code=self.reload_exit, output=b"reload failed")


class FakeClient:
    def __init__(self, container: FakeContainer):
        self.container = container
        self.containers = self

    def get(self, name: str) -> FakeContainer:
        assert name == "swag"
        return self.container


def setup_proxy(tmp_path: Path) -> tuple[Path, str, str, str]:
    proxy_dir = tmp_path / "proxy-confs"
    proxy_dir.mkdir()
    live = proxy_dir / "one.subdomain.conf"
    live.write_text(ORIGINAL)
    _, digest = read_proxy(proxy_dir, live.name)
    return live, live.name, CANDIDATE, digest


def run_activate(tmp_path: Path, live: Path, digest: str, container: FakeContainer) -> dict:
    return swag.activate(
        live.name,
        CANDIDATE,
        digest,
        proxy_dir=live.parent,
        backup_dir=tmp_path / "backups",
        swag_name="swag",
        client=FakeClient(container),
    )


def test_invalid_configuration_restores_without_reload(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer(test_exit=1)

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "validation_failed"
    assert live.read_text() == ORIGINAL
    assert container.commands == [["nginx", "-t"]]


def test_valid_configuration_requests_reload(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer()

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "reload_requested"
    assert live.read_text() == CANDIDATE
    assert container.commands == [["nginx", "-t"], ["nginx", "-s", "reload"]]


def test_auto_reload_enabled_blocks_activation(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer(auto_reload="true")

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "blocked"
    assert live.read_text() == ORIGINAL
    assert container.commands == []


def test_unknown_auto_reload_blocks_activation(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer()
    container.attrs["Config"]["Env"] = []

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "blocked"
    assert live.read_text() == ORIGINAL


def test_reload_failure_restores_file_and_reports_uncertainty(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer(reload_exit=1)

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "active_state_uncertain"
    assert live.read_text() == ORIGINAL


def test_stale_revision_rejected(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    live.write_text("external edit\n")
    container = FakeContainer()

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "conflict"
    assert live.read_text() == "external edit\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_proxy_dir_blocks_before_backup(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer()
    live.parent.chmod(0o555)
    try:
        result = run_activate(tmp_path, live, digest, container)
    finally:
        live.parent.chmod(0o755)

    assert result["status"] == "blocked"
    assert "not writable" in result["message"]
    assert not (tmp_path / "backups").exists()
    assert live.read_text() == ORIGINAL
    assert container.commands == []


def test_foreign_owner_blocks_before_backup(tmp_path: Path, monkeypatch) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    owner = live.stat().st_uid
    monkeypatch.setattr(swag.os, "geteuid", lambda: owner + 1)
    container = FakeContainer()

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "blocked"
    assert f"uid {owner}" in result["message"]
    assert not (tmp_path / "backups").exists()
    assert live.read_text() == ORIGINAL
    assert container.commands == []


def test_status_returns_loaded_names_without_config_contents(tmp_path: Path) -> None:
    container = FakeContainer()
    container.attrs["State"] = {"Status": "running"}

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        assert args == ["nginx", "-T"]
        return SimpleNamespace(
            exit_code=0,
            output=(
                b"# configuration file /config/nginx/proxy-confs/one.subdomain.conf:\n"
                b"proxy_set_header Authorization secret;\n"
            ),
        )

    container.exec_run = exec_run

    result = swag.status(
        swag_name="swag",
        tailscale_name=None,
        cert_dir=tmp_path / "missing",
        client=FakeClient(container),
    )

    assert result["swag"] == {"state": "running", "auto_reload": "false"}
    assert result["included_proxies"] == ["one.subdomain.conf"]
    assert "secret" not in str(result)


def test_status_without_docker_reports_unavailable(tmp_path: Path, monkeypatch) -> None:
    def no_docker():
        raise swag.docker.errors.DockerException("no socket")

    monkeypatch.setattr(swag, "docker_client", no_docker)

    result = swag.status(swag_name="swag", tailscale_name=None, cert_dir=tmp_path)

    assert result["swag"] == {"state": "unavailable", "auto_reload": "unknown"}
    assert result["included_proxies"] is None


def test_certificate_metadata_ignores_invalid_files(tmp_path: Path) -> None:
    directory = tmp_path / "live" / "bad"
    directory.mkdir(parents=True)
    (directory / "cert.pem").write_text("not a certificate")
    assert swag.certificate_metadata(tmp_path / "live") == []


def test_tailscale_status_parses_json_larger_than_log_tail() -> None:
    container = FakeContainer()

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        assert args == ["tailscale", "status", "--json"]
        payload = {"Self": {"Online": True}, "Peer": {"details": "x" * 4000}}
        return SimpleNamespace(exit_code=0, output=json.dumps(payload).encode())

    container.exec_run = exec_run
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda name: container))
    assert swag.tailscale_status(client, "tailscale") == {"state": "online"}


def test_docker_error_during_activation_restores_file(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer()

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        container.commands.append(args)
        raise swag.docker.errors.APIError("socket closed")

    container.exec_run = exec_run

    result = run_activate(tmp_path, live, digest, container)

    assert result["status"] == "active_state_uncertain"
    assert live.read_text() == ORIGINAL
    assert container.commands == [["nginx", "-t"]]
    assert len(list((tmp_path / "backups").iterdir())) == 1


def test_status_survives_docker_timeout_after_connect(tmp_path: Path) -> None:
    import requests

    container = FakeContainer()
    container.attrs["State"] = {"Status": "running"}

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        raise requests.exceptions.ReadTimeout("nginx -T took too long")

    container.exec_run = exec_run

    result = swag.status(
        swag_name="swag", tailscale_name=None, cert_dir=tmp_path, client=FakeClient(container)
    )

    assert result["swag"] == {"state": "unavailable", "auto_reload": "unknown"}
    assert result["included_proxies"] is None


def test_tailscale_status_survives_connection_error() -> None:
    import requests

    def get(name: str):
        raise requests.exceptions.ConnectionError("daemon restarting")

    client = SimpleNamespace(containers=SimpleNamespace(get=get))
    assert swag.tailscale_status(client, "tailscale") == {"state": "unavailable"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_certificate_metadata_survives_unlistable_folder(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    live.chmod(0o311)
    try:
        assert swag.certificate_metadata(live) == []
    finally:
        live.chmod(0o755)


def test_write_atomic_skips_fchown_when_owner_matches(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "one.subdomain.conf"
    target.write_text(ORIGINAL)
    calls = []
    monkeypatch.setattr(swag.os, "fchown", lambda *args: calls.append(args))

    swag._write_atomic(target, CANDIDATE.encode())

    assert target.read_text() == CANDIDATE
    assert calls == []


def test_write_atomic_warns_when_owner_cannot_be_kept(tmp_path: Path, monkeypatch, caplog) -> None:
    target = tmp_path / "one.subdomain.conf"
    target.write_text(ORIGINAL)
    gid = target.stat().st_gid
    monkeypatch.setattr(swag.os, "getegid", lambda: gid + 1)

    def refuse(*args):
        raise PermissionError("not permitted")

    monkeypatch.setattr(swag.os, "fchown", refuse)

    with caplog.at_level("WARNING", logger="backend.app.swag"):
        swag._write_atomic(target, CANDIDATE.encode())

    assert target.read_text() == CANDIDATE
    assert "Could not keep the original owner of one.subdomain.conf" in caplog.text


def test_certificate_metadata_reports_unreadable_certificate(tmp_path: Path, monkeypatch) -> None:
    directory = tmp_path / "live" / "example.com"
    directory.mkdir(parents=True)
    (directory / "cert.pem").write_text("unreadable")
    original_read_bytes = Path.read_bytes

    def read_bytes(self):
        if self.name == "cert.pem":
            raise PermissionError("denied")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    assert swag.certificate_metadata(tmp_path / "live") == [
        {"name": "example.com", "expires_at": None}
    ]


def test_docker_client_uses_bounded_timeout(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(swag.docker, "from_env", lambda **kwargs: seen.update(kwargs))

    swag.docker_client()

    assert seen == {"timeout": swag.DOCKER_TIMEOUT}
    assert swag.DOCKER_TIMEOUT == 30


NEW_NAME = "new.subdomain.conf"
MAY_STILL_BE_SERVED = (
    "SWAG may still be serving it until it is reloaded. Reload or restart SWAG to be sure."
)


def setup_new(tmp_path: Path) -> Path:
    proxy_dir = tmp_path / "proxy-confs"
    proxy_dir.mkdir()
    return proxy_dir / NEW_NAME


def activate_new(
    tmp_path: Path, path: Path, container: FakeContainer, content: str = CANDIDATE
) -> dict:
    return swag.activate(
        path.name,
        content,
        NEW_FILE,
        proxy_dir=path.parent,
        backup_dir=tmp_path / "backups",
        swag_name="swag",
        client=FakeClient(container),
    )


def during_test(container: FakeContainer, action) -> None:
    """Run ``action`` while ``nginx -t`` is running."""
    original = container.exec_run

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        result = original(args, demux)
        if args == ["nginx", "-t"]:
            action()
        return result

    container.exec_run = exec_run


def test_new_file_is_created(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer()
    previous = os.umask(0o077)
    try:
        result = activate_new(tmp_path, path, container)
    finally:
        os.umask(previous)

    assert result["status"] == "reload_requested"
    assert path.read_bytes() == CANDIDATE.encode()
    assert path.stat().st_mode & 0o777 == 0o644
    assert container.commands == [["nginx", "-t"], ["nginx", "-s", "reload"]]
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("kind", ["file", "folder", "broken symlink"])
def test_new_file_conflict_keeps_existing(tmp_path: Path, kind: str) -> None:
    path = setup_new(tmp_path)
    if kind == "file":
        path.write_text(ORIGINAL)
    elif kind == "folder":
        path.mkdir()
    else:
        path.symlink_to(tmp_path / "nowhere")
    container = FakeContainer()

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "conflict"
    assert container.commands == []
    if kind == "file":
        assert path.read_text() == ORIGINAL
    elif kind == "folder":
        assert path.is_dir()
    else:
        assert path.is_symlink()
        assert not (tmp_path / "nowhere").exists()


def test_new_file_added_after_the_check_is_not_overwritten(tmp_path: Path, monkeypatch) -> None:
    path = setup_new(tmp_path)
    path.write_text(ORIGINAL)
    monkeypatch.setattr(swag, "entry_exists", lambda *args: False)
    container = FakeContainer()

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "conflict"
    assert path.read_text() == ORIGINAL
    assert container.commands == []


def test_new_file_needs_subdomain_name(tmp_path: Path) -> None:
    path = setup_new(tmp_path).with_name("x.conf")
    container = FakeContainer()

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "rejected"
    assert not path.exists()


def test_new_file_removed_when_validation_fails(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(test_exit=1)

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "validation_failed"
    assert "test failed" in result["message"]
    assert f"{NEW_NAME} was removed" in result["message"]
    assert MAY_STILL_BE_SERVED not in result["message"]
    assert not path.exists()
    assert container.commands == [["nginx", "-t"]]


def test_new_file_removed_when_reload_fails(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(reload_exit=1)

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "active_state_uncertain"
    assert f"{NEW_NAME} was removed" in result["message"]
    assert "restored" not in result["message"]
    assert MAY_STILL_BE_SERVED in result["message"]
    assert not path.exists()


@pytest.mark.parametrize("error", [swag.docker.errors.APIError("closed"), OSError("timeout")])
@pytest.mark.parametrize("step", ["test", "reload"])
def test_new_file_removed_when_docker_drops(tmp_path: Path, error: Exception, step: str) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer()
    original = container.exec_run

    def exec_run(args: list[str], demux: bool = False) -> SimpleNamespace:
        if step == "test" or args != ["nginx", "-t"]:
            raise error
        return original(args, demux)

    container.exec_run = exec_run

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "active_state_uncertain"
    assert f"{NEW_NAME} was removed" in result["message"]
    assert (MAY_STILL_BE_SERVED in result["message"]) is (step == "reload")
    assert not path.exists()


@pytest.mark.parametrize("cause", ["changed", "not removable"])
def test_reload_advice_is_not_given_while_the_file_remains(
    tmp_path: Path, monkeypatch, cause: str
) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(reload_exit=1)
    if cause == "changed":
        during_test(container, lambda: path.write_text(ORIGINAL))
    else:
        refuse_unlink(monkeypatch)

    result = activate_new(tmp_path, path, container)

    # Reloading now would load the file, not stop SWAG from serving it.
    assert MAY_STILL_BE_SERVED not in result["message"]
    assert "a reload will load it" in result["message"]
    assert path.exists()


def conflict_warning(name: str) -> bytes:
    return f'nginx: [warn] conflicting server name "{name}" on 0.0.0.0:443, ignored\n'.encode()


@pytest.mark.parametrize("written", ["wiki.example.com", '"Wiki.example.com"', "other.* wiki.*"])
def test_new_file_removed_when_nginx_reports_its_name_is_taken(
    tmp_path: Path, written: str
) -> None:
    path = setup_new(tmp_path)
    name = "wiki.*" if "*" in written else "wiki.example.com"
    # Enough later output to push the warning out of a shortened message.
    output = conflict_warning(name) * 2 + b"nginx: [warn] something else\n" * 500
    container = FakeContainer(test_output=output)

    result = activate_new(tmp_path, path, container, f"server {{ server_name {written}; }}\n")

    assert result["status"] == "validation_failed"
    assert f"Another loaded configuration already serves {name}." in result["message"]
    assert f"{NEW_NAME} was removed" in result["message"]
    assert "[warn]" not in result["message"]
    assert not path.exists()
    assert container.commands == [["nginx", "-t"]]


def test_name_repeated_in_the_new_file_is_not_blamed_on_another(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(test_output=conflict_warning("wiki.example.com"))

    result = activate_new(
        tmp_path, path, container, "server { server_name wiki.example.com;}\n" * 2
    )

    assert result["status"] == "validation_failed"
    assert "This file names wiki.example.com more than once" in result["message"]
    assert not path.exists()


def test_new_file_ignores_conflicts_about_other_names(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(test_output=conflict_warning("old.example.com"))
    content = "server {\n    # server_name old.example.com;\n    server_name wiki.example.com;\n}\n"

    result = activate_new(tmp_path, path, container, content)

    assert result["status"] == "reload_requested"
    assert path.exists()


def test_existing_file_activation_ignores_name_conflicts(tmp_path: Path) -> None:
    live, _, _, digest = setup_proxy(tmp_path)
    container = FakeContainer(test_output=conflict_warning("wiki.example.com"))

    result = swag.activate(
        live.name,
        "server { server_name wiki.example.com; }\n",
        digest,
        proxy_dir=live.parent,
        backup_dir=tmp_path / "backups",
        swag_name="swag",
        client=FakeClient(container),
    )

    assert result["status"] == "reload_requested"


def test_new_file_validation_message_stays_short(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(test_exit=1, test_output=b"x" * 5000 + b"the end")

    result = activate_new(tmp_path, path, container)

    assert "the end" in result["message"]
    assert len(result["message"]) < 3200


def test_new_file_blocked_by_auto_reload(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(auto_reload="true")

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "blocked"
    assert not path.exists()
    assert container.commands == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_new_file_blocked_by_unwritable_folder(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer()
    path.parent.chmod(0o555)
    try:
        result = activate_new(tmp_path, path, container)
    finally:
        path.parent.chmod(0o755)

    assert result["status"] == "blocked"
    assert "not writable" in result["message"]
    assert not path.exists()
    assert container.commands == []


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError(28, "No space left")])
def test_new_file_blocked_when_it_cannot_be_created(tmp_path: Path, monkeypatch, error) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer()
    real_open = os.open

    def fake_open(target, *args, **kwargs):
        if Path(target) == path:
            raise error
        return real_open(target, *args, **kwargs)

    monkeypatch.setattr(swag.os, "open", fake_open)

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "blocked"
    assert NEW_NAME in result["message"]
    assert not path.exists()
    assert container.commands == []


def fail_write_partway(monkeypatch) -> None:
    real_write = os.write
    calls = []

    def write(fd: int, data: bytes) -> int:
        if calls:
            raise OSError(28, "No space left")
        calls.append(fd)
        return real_write(fd, data[:5])

    monkeypatch.setattr(swag.os, "write", write)


def test_partly_written_new_file_is_removed(tmp_path: Path, monkeypatch) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer()
    fail_write_partway(monkeypatch)

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "blocked"
    assert not path.exists()
    assert container.commands == []


def refuse_unlink(monkeypatch) -> None:
    def unlink(target, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(swag.os, "unlink", unlink)


def test_partly_written_new_file_that_cannot_be_removed(tmp_path: Path, monkeypatch) -> None:
    path = setup_new(tmp_path)
    fail_write_partway(monkeypatch)
    refuse_unlink(monkeypatch)

    result = activate_new(tmp_path, path, FakeContainer())

    assert result["status"] == "active_state_uncertain"
    assert f"Could not remove {NEW_NAME}" in result["message"]


@pytest.mark.parametrize("failure", [{"test_exit": 1}, {"reload_exit": 1}])
def test_new_file_that_cannot_be_removed_is_named(
    tmp_path: Path, monkeypatch, failure: dict
) -> None:
    path = setup_new(tmp_path)
    refuse_unlink(monkeypatch)

    result = activate_new(tmp_path, path, FakeContainer(**failure))

    assert result["status"] == "active_state_uncertain"
    assert f"Could not remove {NEW_NAME}" in result["message"]
    assert path.read_text() == CANDIDATE


@pytest.mark.parametrize(
    ("failure", "status"),
    [({"test_exit": 1}, "validation_failed"), ({"reload_exit": 1}, "active_state_uncertain")],
)
def test_failed_new_file_kept_if_changed_by_someone_else(
    tmp_path: Path, failure: dict, status: str
) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(**failure)
    during_test(container, lambda: path.write_text(ORIGINAL))

    result = activate_new(tmp_path, path, container)

    assert result["status"] == status
    assert "left in place" in result["message"]
    assert path.read_text() == ORIGINAL


def test_failed_new_file_replaced_by_symlink_is_kept(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    other = tmp_path / "other"
    other.write_text(CANDIDATE)
    container = FakeContainer(test_exit=1)

    def replace() -> None:
        path.unlink()
        path.symlink_to(other)

    during_test(container, replace)

    result = activate_new(tmp_path, path, container)

    assert "left in place" in result["message"]
    assert path.is_symlink()
    assert other.read_text() == CANDIDATE


def test_failed_new_file_already_removed_by_someone_else(tmp_path: Path) -> None:
    path = setup_new(tmp_path)
    container = FakeContainer(test_exit=1)
    during_test(container, path.unlink)

    result = activate_new(tmp_path, path, container)

    assert result["status"] == "validation_failed"
    assert "no longer there" in result["message"]
