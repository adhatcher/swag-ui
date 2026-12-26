from pathlib import Path
from types import SimpleNamespace

import docker
import pytest

from backend.app.publish import (
    ContainerNotFound,
    ProxyFolderUnavailable,
    PublishError,
    PublishRequest,
    list_containers,
    plan,
)
from backend.app.settings import Settings

SECRET = "API_TOKEN=do-not-return"


def binding(host_port: str, ip: str = "") -> dict:
    return {"HostIp": ip, "HostPort": host_port}


def inspect(
    name: str,
    *,
    image: str = "example/app:latest",
    state: str = "running",
    mode: str = "bridge",
    networks: tuple[str, ...] | None = None,
    exposed: tuple[str, ...] = (),
    bindings: dict | None = None,
    live_ports: dict | None = None,
) -> dict:
    networks = (mode,) if networks is None else networks
    # A running container normally has its configured ports live.
    if live_ports is None and state == "running":
        live_ports = bindings
    return {
        "Name": f"/{name}",
        "State": {"Status": state},
        "Config": {
            "Image": image,
            "Env": [SECRET],
            "ExposedPorts": {key: {} for key in exposed} or None,
        },
        "HostConfig": {"NetworkMode": mode, "PortBindings": bindings or {}},
        "NetworkSettings": {
            "Networks": {network: {} for network in networks},
            "Ports": live_ports or {},
        },
    }


def swag_attrs(mode: str = "proxynet", networks: tuple[str, ...] = ("proxynet", "bridge")) -> dict:
    return inspect("swag", mode=mode, networks=networks)


class FakeClient:
    def __init__(self, *containers: dict, swag: dict | None = None):
        everything = [swag or swag_attrs(), *containers]
        self.by_name = {attrs["Name"][1:]: attrs for attrs in everything}
        self.requested: list[str] = []
        self.containers = self
        self.api = SimpleNamespace(containers=self._list)

    def _list(self, all: bool = False) -> list[dict]:
        assert all is True
        return [
            {
                "Names": [f"/other/{name}-alias", f"/{name}"],
                "State": attrs["State"]["Status"],
                "Image": attrs["Config"]["Image"],
            }
            for name, attrs in self.by_name.items()
        ]

    def get(self, name: str) -> SimpleNamespace:
        self.requested.append(name)
        if name not in self.by_name:
            raise docker.errors.NotFound("no such container")
        return SimpleNamespace(attrs=self.by_name[name])


@pytest.fixture
def proxy_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "proxy-confs"
    directory.mkdir()
    return directory


def make_settings(proxy_dir: Path, **changes) -> Settings:
    values = {
        "proxy_dir": proxy_dir,
        "data_dir": proxy_dir.parent,
        "backup_dir": proxy_dir.parent / "backups",
        "cert_dir": proxy_dir.parent / "certs",
        "swag_container_name": "swag",
        "tailscale_container_name": None,
        "admin_password": "x" * 16,
        "session_secret": "x" * 32,
        "cookie_secure": True,
        "allowed_hosts": ("localhost",),
        "litellm_url": None,
        "litellm_key": None,
        "litellm_model": None,
        "domain": "example.com",
        "server_address": "192.168.1.10",
        "tailnet": "tail1234.ts.net",
    }
    values.update(changes)
    return Settings(**values)


def run(
    proxy_dir: Path,
    client: FakeClient,
    container: str = "wikijs3",
    access: str = "public",
    subdomain: str = "wiki",
    settings: dict | None = None,
    **request,
) -> dict:
    return plan(
        PublishRequest(subdomain, container, access, **request),
        settings=make_settings(proxy_dir, **(settings or {})),
        client=client,
    )


def shared(name: str = "wikijs3", **changes) -> dict:
    changes.setdefault("exposed", ("3000/tcp",))
    return inspect(name, mode="proxynet", **changes)


def published(name: str = "wikijs3", port: str = "4001", ip: str = "", **changes) -> dict:
    return inspect(
        name, exposed=("4000/tcp",), bindings={"4000/tcp": [binding(port, ip)]}, **changes
    )


def sample_text(name: str = "radarr", port: str = "7878", proto: str = "http") -> str:
    return (
        "server {\n"
        f"    server_name {name}.*;\n"
        "    # sample setting\n"
        "    location / {\n"
        f"        set $upstream_app {name};\n"
        f"        set $upstream_port {port};\n"
        f"        set $upstream_proto {proto};\n"
        "    }\n"
        "}\n"
    )


def test_list_containers_is_sorted_and_hides_swag() -> None:
    client = FakeClient(shared("zeta"), shared("Alpha", state="exited", image="a/alpha:1"))

    assert list_containers(client, "SWAG") == [
        {"name": "Alpha", "state": "exited", "image": "a/alpha:1"},
        {"name": "zeta", "state": "running", "image": "example/app:latest"},
    ]


@pytest.mark.parametrize("names", [{"Names": None}, {}, {"Names": []}, {"Names": ["/a/alias"]}])
def test_list_containers_skips_entries_without_a_name(names: dict) -> None:
    client = FakeClient(shared("zeta"))
    listed = client.api.containers(all=True)
    client.api.containers = lambda all: [{"State": "dead", "Image": "x", **names}, *listed]

    assert [item["name"] for item in list_containers(client, "swag")] == ["zeta"]


def test_shared_network_uses_name_and_internal_port(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(shared()))

    assert result["status"] == "ready"
    assert result["route"] == {"protocol": "http", "address": "wikijs3", "port": 3000}
    assert result["name"] == "wiki.subdomain.conf"
    assert result["url"] == "https://wiki.example.com"
    assert result["access"] == "public"
    assert result["subdomain"] == "wiki"
    assert result["container"] == {"name": "wikijs3", "state": "running"}
    assert result["ports"] == [3000]
    assert result["sample"] is None
    assert result["note"] is None
    assert "server_name wiki.example.com;" in result["content"]
    assert "set $upstream_app wikijs3;" in result["content"]
    assert SECRET not in str(result)
    assert "command" not in result


def test_default_bridge_uses_server_address_and_published_port(proxy_dir: Path) -> None:
    swag = swag_attrs(mode="bridge", networks=("bridge",))
    client = FakeClient(published(), swag=swag)

    result = run(proxy_dir, client)

    assert result["route"] == {"protocol": "http", "address": "192.168.1.10", "port": 4001}
    assert result["ports"] == [4000]


@pytest.mark.parametrize("ip", ["0.0.0.0", "::"])
def test_wildcard_binding_uses_server_address(proxy_dir: Path, ip: str) -> None:
    result = run(proxy_dir, FakeClient(published(ip=ip)))

    assert result["route"]["address"] == "192.168.1.10"


def test_running_container_reports_the_assigned_port(proxy_dir: Path) -> None:
    container = inspect(
        "wikijs3",
        bindings={"4000/tcp": [binding("")]},
        live_ports={"4000/tcp": [binding("32768", "0.0.0.0")], "9000/tcp": None},
    )

    result = run(proxy_dir, FakeClient(container))

    assert result["route"]["port"] == 32768


def test_stopped_container_uses_configured_bindings(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(published(state="exited")))

    assert result["status"] == "ready"
    assert result["route"]["port"] == 4001
    assert result["container"]["state"] == "exited"


def test_swag_on_host_network_shares_nothing(proxy_dir: Path) -> None:
    swag = swag_attrs(mode="host", networks=("host", "proxynet"))
    client = FakeClient(published(networks=("proxynet",)), swag=swag)

    result = run(proxy_dir, client)

    assert result["route"]["address"] == "192.168.1.10"


def test_host_network_uses_own_port(proxy_dir: Path) -> None:
    client = FakeClient(inspect("wikijs3", mode="host", exposed=("8096/tcp",)))

    public = run(proxy_dir, client)
    private = run(proxy_dir, client, access="private")

    assert public["route"] == {"protocol": "http", "address": "192.168.1.10", "port": 8096}
    assert private["route"] == {"protocol": "http", "address": "127.0.0.1", "port": 8096}


@pytest.mark.parametrize(
    "container",
    [published(), inspect("wikijs3", mode="host", exposed=("8096/tcp",))],
    ids=["published", "host"],
)
def test_missing_server_address_is_explained(proxy_dir: Path, container: dict) -> None:
    result = run(proxy_dir, FakeClient(container), settings={"server_address": None})

    assert result["status"] == "unreachable"
    assert "SWAG_UI_SERVER_ADDRESS" in result["reason"]
    assert result["route"] is None
    assert result["ports"] == []
    assert "content" not in result


@pytest.mark.parametrize("access", ["public", "private"])
def test_borrowed_network_is_unreachable(proxy_dir: Path, access: str) -> None:
    container = inspect("wikijs3", mode="container:abc123", networks=(), exposed=("80/tcp",))

    result = run(proxy_dir, FakeClient(container), access=access)

    assert result["status"] == "unreachable"
    assert "another container" in result["reason"]
    assert result["route"] is None


@pytest.mark.parametrize("access", ["public", "private"])
def test_container_without_network_is_unreachable(proxy_dir: Path, access: str) -> None:
    result = run(proxy_dir, FakeClient(inspect("wikijs3", mode="none")), access=access)

    assert result["status"] == "unreachable"
    assert "no network" in result["reason"]


def test_loopback_port_is_private_only(proxy_dir: Path) -> None:
    client = FakeClient(published(ip="127.0.0.1"))

    public = run(proxy_dir, client)
    private = run(proxy_dir, client, access="private")

    assert public["status"] == "unreachable"
    assert "127.0.0.1" in public["reason"]
    assert private["status"] == "ready"
    assert private["route"] == {"protocol": "http", "address": "127.0.0.1", "port": 4001}


def test_specific_ip_binding_is_used_for_both(proxy_dir: Path) -> None:
    client = FakeClient(published(ip="192.168.1.10"))

    public = run(proxy_dir, client, settings={"server_address": None})
    private = run(proxy_dir, client, access="private")

    assert public["route"]["address"] == "192.168.1.10"
    assert private["command"].endswith(" http://192.168.1.10:4001")


def test_ipv6_target_is_bracketed(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(published(ip="fd00::10")), access="private")

    assert result["command"].endswith(" http://[fd00::10]:4001")


def test_multiple_ports_ask(proxy_dir: Path) -> None:
    client = FakeClient(shared(exposed=("8080/tcp", "80/tcp", "53/udp")))

    asked = run(proxy_dir, client)
    chosen = run(proxy_dir, client, port=8080)

    assert asked["status"] == "choose_port"
    assert asked["ports"] == [80, 8080]
    assert asked["route"] is None
    assert "content" not in asked
    assert chosen["status"] == "ready"
    assert chosen["route"]["port"] == 8080


def test_container_without_ports_asks(proxy_dir: Path) -> None:
    client = FakeClient(shared(exposed=()))

    result = run(proxy_dir, client)

    assert result["status"] == "choose_port"
    assert result["ports"] == []
    assert run(proxy_dir, client, port=5000)["route"]["port"] == 5000


@pytest.mark.parametrize("access", ["public", "private"])
def test_typed_port_must_be_published(proxy_dir: Path, access: str) -> None:
    result = run(proxy_dir, FakeClient(published()), access=access, port=9999)

    assert result["status"] == "unreachable"
    assert "9999" in result["reason"]
    assert result["ports"] == [4000]


@pytest.mark.parametrize(
    ("container", "image"),
    [("Radarr", "example/movies"), ("movies", "lscr.io/linuxserver/radarr:latest")],
)
def test_sample_supplies_port_and_protocol(proxy_dir: Path, container: str, image: str) -> None:
    (proxy_dir / "radarr.subdomain.conf.sample").write_text(sample_text(proto="https"))
    client = FakeClient(shared(container, image=image, exposed=("7878/tcp", "9000/tcp")))

    result = run(proxy_dir, client, container=container, subdomain="films")

    assert result["route"] == {"protocol": "https", "address": container, "port": 7878}
    assert result["sample"] == "radarr.subdomain.conf.sample"
    assert result["note"] is None
    assert "# sample setting" in result["content"]
    assert "server_name films.example.com;" in result["content"]


def test_sample_matches_image_with_digest(proxy_dir: Path) -> None:
    (proxy_dir / "radarr.subdomain.conf.sample").write_text(sample_text())
    image = "registry.example.com:5000/radarr@sha256:" + "a" * 64
    client = FakeClient(shared("movies", image=image, exposed=("7878/tcp",)))

    result = run(proxy_dir, client, container="movies")

    assert result["sample"] == "radarr.subdomain.conf.sample"


def test_typed_protocol_beats_the_sample(proxy_dir: Path) -> None:
    (proxy_dir / "wikijs3.subdomain.conf.sample").write_text(sample_text(proto="https"))

    result = run(proxy_dir, FakeClient(shared()), protocol="http")

    assert result["route"]["protocol"] == "http"


def test_unpublished_sample_port_asks_instead_of_guessing(proxy_dir: Path) -> None:
    (proxy_dir / "wikijs3.subdomain.conf.sample").write_text(sample_text(port="3000"))
    container = inspect(
        "wikijs3",
        exposed=("3000/tcp", "4000/tcp"),
        bindings={"4000/tcp": [binding("4001")]},
    )

    result = run(proxy_dir, FakeClient(container))

    assert result["status"] == "choose_port"
    assert result["ports"] == [4000]
    assert "3000" in result["reason"]


@pytest.mark.parametrize("access", ["public", "private"])
def test_unusable_sample_falls_back_with_note(proxy_dir: Path, access: str) -> None:
    (proxy_dir / "wikijs3.subdomain.conf.sample").write_text("server {}\n")

    container = published()
    result = run(proxy_dir, FakeClient(container), access=access)

    assert result["status"] == "ready"
    assert result["sample"] is None
    assert "wikijs3.subdomain.conf.sample" in result["note"]


def test_symlinked_sample_is_not_followed(proxy_dir: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside"
    target.write_text(sample_text())
    (proxy_dir / "wikijs3.subdomain.conf.sample").symlink_to(target)

    result = run(proxy_dir, FakeClient(shared()))

    assert result["sample"] is None
    assert result["route"]["port"] == 3000
    assert result["note"]


def test_private_command(proxy_dir: Path) -> None:
    client = FakeClient(published(port="3000"))

    result = run(proxy_dir, client, access="private")

    assert result["command"] == (
        "tailscale serve --service=svc:wiki --https=443 http://127.0.0.1:3000"
    )
    assert result["undo"] == "tailscale serve clear svc:wiki"
    assert result["url"] == "https://wiki.tail1234.ts.net"
    assert "name" not in result
    assert "content" not in result
    assert SECRET not in str(result)


def test_private_https_container_skips_certificate_check(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(published()), access="private", protocol="https")

    assert result["command"].endswith(" https+insecure://127.0.0.1:4001")


def test_private_without_tailnet_or_domain(proxy_dir: Path) -> None:
    result = run(
        proxy_dir,
        FakeClient(published()),
        access="private",
        settings={"tailnet": None, "domain": None},
    )

    assert result["url"] == "https://wiki.<your tailnet>"
    assert result["status"] == "ready"


def test_private_without_published_port_is_unreachable(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(shared()), access="private")

    assert result["status"] == "unreachable"
    assert "Publish" in result["reason"]
    assert "command" not in result


def test_container_name_ignores_case(proxy_dir: Path) -> None:
    client = FakeClient(shared("Grafana"))

    result = run(proxy_dir, client, container="grafana")

    assert result["container"]["name"] == "Grafana"
    assert result["route"]["address"] == "Grafana"
    assert "grafana" not in client.requested


def test_missing_container_suggests(proxy_dir: Path) -> None:
    client = FakeClient(shared("Grafana"), shared("grafana-db"), shared("plex"))

    with pytest.raises(ContainerNotFound) as error:
        run(proxy_dir, client, container="grafanna")

    assert error.value.suggestions[0] == "Grafana"
    assert "plex" not in error.value.suggestions
    assert client.requested == []


def test_suggestions_include_substrings_and_stop_at_five(proxy_dir: Path) -> None:
    client = FakeClient(*[shared(f"media-server-number-{index}") for index in range(7)])

    with pytest.raises(ContainerNotFound) as error:
        run(proxy_dir, client, container="media")

    assert len(error.value.suggestions) == 5


def test_container_removed_after_listing_is_not_found(proxy_dir: Path) -> None:
    client = FakeClient(shared())

    def get(name: str):
        raise docker.errors.NotFound("gone")

    client.get = get

    with pytest.raises(ContainerNotFound):
        run(proxy_dir, client, access="private")


def test_docker_errors_propagate(proxy_dir: Path) -> None:
    client = FakeClient(shared())

    def refuse(all: bool = False):
        raise docker.errors.APIError("down")

    client.api.containers = refuse

    with pytest.raises(docker.errors.APIError):
        run(proxy_dir, client)


def test_swag_itself_is_refused(proxy_dir: Path) -> None:
    with pytest.raises(PublishError, match="SWAG"):
        run(proxy_dir, FakeClient(), container="Swag")


@pytest.mark.parametrize(
    ("file_name", "text"),
    [
        ("wiki.subdomain.conf", "server {}\n"),
        ("wikijs.subdomain.conf", "server { server_name wiki.*; }\n"),
    ],
)
def test_taken_subdomain(proxy_dir: Path, file_name: str, text: str) -> None:
    (proxy_dir / file_name).write_text(text)
    client = FakeClient(published())

    with pytest.raises(PublishError, match=file_name):
        run(proxy_dir, client)
    assert run(proxy_dir, client, access="private")["status"] == "ready"


@pytest.mark.parametrize("kind", ["directory", "broken link"])
def test_any_entry_with_the_file_name_is_taken(proxy_dir: Path, kind: str) -> None:
    path = proxy_dir / "wiki.subdomain.conf"
    if kind == "directory":
        path.mkdir()
    else:
        path.symlink_to(proxy_dir / "missing")

    with pytest.raises(PublishError, match="wiki.subdomain.conf"):
        run(proxy_dir, FakeClient(shared()))


def test_public_needs_domain(proxy_dir: Path) -> None:
    with pytest.raises(PublishError, match="SWAG_UI_DOMAIN"):
        run(proxy_dir, FakeClient(shared()), settings={"domain": None})


def test_pasted_address_is_accepted(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(shared()), subdomain="Wiki.example.com")

    assert result["subdomain"] == "wiki"


def test_manual_address_is_used_as_typed(proxy_dir: Path) -> None:
    container = inspect("wikijs3", mode="container:abc123", networks=())

    result = run(proxy_dir, FakeClient(container), address="192.168.1.20", port=8443)

    assert result["status"] == "ready"
    assert result["route"] == {"protocol": "http", "address": "192.168.1.20", "port": 8443}
    assert "set $upstream_app 192.168.1.20;" in result["content"]


@pytest.mark.parametrize(
    "changes",
    [
        {"subdomain": "a.b"},
        {"access": "both"},
        {"container": "  "},
        {"port": 0},
        {"port": 70000},
        {"protocol": "ftp"},
        {"address": "192.168.1.20"},
        {"address": "bad;address", "port": 80},
    ],
)
def test_invalid_input_is_refused(proxy_dir: Path, changes: dict) -> None:
    with pytest.raises(PublishError):
        run(proxy_dir, FakeClient(shared()), **changes)


def two_ports(first: list[dict] | None, second: list[dict] | None, **changes) -> dict:
    bindings = {key: value for key, value in (("4000/tcp", first), ("8080/tcp", second)) if value}
    return inspect("wikijs3", exposed=("4000/tcp", "8080/tcp"), bindings=bindings, **changes)


@pytest.mark.parametrize("access", ["public", "private"])
def test_only_published_port_names_the_others(proxy_dir: Path, access: str) -> None:
    client = FakeClient(two_ports([binding("4001")], None))

    result = run(proxy_dir, client, access=access)

    assert result["status"] == "ready"
    assert result["reason"].endswith(
        "It is the only published TCP port; port 8080 is not published."
    )


def test_loopback_port_is_not_called_unpublished(proxy_dir: Path) -> None:
    client = FakeClient(two_ports([binding("4001")], [binding("8081", "127.0.0.1")]))

    result = run(proxy_dir, client)

    assert "port 8080 is published only on a loopback address" in result["reason"]
    assert "not published" not in result["reason"]


def test_pasted_private_address_is_accepted(proxy_dir: Path) -> None:
    result = run(
        proxy_dir,
        FakeClient(published()),
        access="private",
        subdomain="Wiki.Tail1234.ts.net",
        settings={"tailnet": "TAIL1234.ts.net"},
    )

    assert result["subdomain"] == "wiki"


@pytest.mark.parametrize("sample_port", [None, "4000"])
def test_server_address_is_named_beside_a_specific_binding(
    proxy_dir: Path, sample_port: str | None
) -> None:
    if sample_port:
        (proxy_dir / "wikijs3.subdomain.conf.sample").write_text(sample_text(port=sample_port))
    client = FakeClient(two_ports([binding("4001")], [binding("8081", "192.168.1.10")]))

    result = run(proxy_dir, client, settings={"server_address": None})

    assert "SWAG_UI_SERVER_ADDRESS" in result["reason"]
    assert "not published" not in result["reason"]
    assert result["ports"] == [8080]


def test_typed_port_needing_server_address_says_so(proxy_dir: Path) -> None:
    client = FakeClient(two_ports([binding("4001")], [binding("8081", "192.168.1.10")]))

    result = run(proxy_dir, client, port=4000, settings={"server_address": None})

    assert result["status"] == "unreachable"
    assert "SWAG_UI_SERVER_ADDRESS" in result["reason"]
    assert "not published" not in result["reason"]


@pytest.mark.parametrize("access", ["public", "private"])
@pytest.mark.parametrize("host_port", ["", "0", "8000-8010"])
@pytest.mark.parametrize("port", [None, 4000])
def test_stopped_container_without_assigned_port(
    proxy_dir: Path, access: str, host_port: str, port: int | None
) -> None:
    client = FakeClient(published(port=host_port, state="exited"))

    result = run(proxy_dir, client, access=access, port=port)

    assert result["status"] == "unreachable"
    assert "when the container starts" in result["reason"]
    assert "check again" in result["reason"]
    assert "published" not in result["reason"]


def test_running_container_ignores_configured_bindings(proxy_dir: Path) -> None:
    result = run(proxy_dir, FakeClient(published(live_ports={})))

    assert result["status"] == "unreachable"
    assert "no port is published" in result["reason"]


def test_docker_is_given_its_own_name(proxy_dir: Path) -> None:
    client = FakeClient(shared())
    typed = "".join(["wiki", "js3"])

    run(proxy_dir, client, container=typed)

    assert client.requested[0] == typed
    assert client.requested[0] is not typed


def test_unlistable_folder_during_conflict_check(proxy_dir: Path, monkeypatch) -> None:
    def refuse(*args):
        raise PermissionError("denied")

    monkeypatch.setattr("backend.app.publish.serving_file", refuse)

    with pytest.raises(ProxyFolderUnavailable):
        run(proxy_dir, FakeClient(shared()))


def test_public_note_names_files_that_could_not_be_checked(proxy_dir: Path) -> None:
    (proxy_dir / "old.subdomain.conf").write_bytes(b"\xff")
    client = FakeClient(published())
    unchecked = "Could not check old.subdomain.conf for this address."

    assert run(proxy_dir, client)["note"] == unchecked
    assert run(proxy_dir, client, access="private")["note"] is None

    (proxy_dir / "older.subfolder.conf").write_bytes(b"\xff")
    (proxy_dir / "wikijs3.subdomain.conf.sample").write_text("server {}\n")
    note = run(proxy_dir, client)["note"]
    assert "wikijs3.subdomain.conf.sample could not be used" in note
    assert note.endswith(
        " Could not check old.subdomain.conf, older.subfolder.conf for this address."
    )


def test_private_note_says_existing_access_stays(proxy_dir: Path) -> None:
    (proxy_dir / "wikijs.subdomain.conf").write_text("server { server_name wiki.*; }\n")
    client = FakeClient(published())
    existing = (
        "wikijs.subdomain.conf already serves wiki.example.com through SWAG. "
        "That stays public or private as it is now."
    )

    assert run(proxy_dir, client, access="private")["note"] == existing
    without_domain = run(proxy_dir, client, access="private", settings={"domain": None})
    assert without_domain["note"] is None

    (proxy_dir / "wikijs3.subdomain.conf.sample").write_text("server {}\n")
    note = run(proxy_dir, client, access="private")["note"]
    assert "wikijs3.subdomain.conf.sample could not be used" in note
    assert note.endswith(f" {existing}")
