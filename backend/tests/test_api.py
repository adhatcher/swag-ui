import json
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import docker
import pytest
import requests
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.tests.test_publish import FakeClient, binding, inspect

ORIGINAL = "server { listen 443; }\n"
JSON_TYPE = {"Content-Type": "application/json"}


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "proxy_dir": tmp_path / "proxy-confs",
        "data_dir": tmp_path / "data",
        "backup_dir": tmp_path / "data" / "backups",
        "cert_dir": tmp_path / "certs",
        "swag_container_name": "swag",
        "tailscale_container_name": None,
        "admin_password": "very-long-test-password",
        "session_secret": "a" * 32,
        "cookie_secure": False,
        "allowed_hosts": ("testserver",),
        "litellm_url": None,
        "litellm_key": None,
        "litellm_model": None,
        "domain": None,
        "server_address": None,
        "tailnet": None,
    }
    values.update(overrides)
    return Settings(**values)


def make_proxy(tmp_path: Path) -> Path:
    proxy_dir = tmp_path / "proxy-confs"
    proxy_dir.mkdir()
    (proxy_dir / "one.subdomain.conf").write_text(ORIGINAL)
    return proxy_dir


def login(client: TestClient, settings: Settings) -> dict:
    token = client.get("/api/session").json()["csrf_token"]
    token = client.post(
        "/api/login",
        json={"password": settings.admin_password},
        headers={"X-CSRF-Token": token},
    ).json()["csrf_token"]
    return {"X-CSRF-Token": token}


def create_draft(client: TestClient, headers: dict) -> str:
    proxy = client.get("/api/proxies/one.subdomain.conf").json()
    body = {"name": proxy["name"], "content": "edited\n", "base_hash": proxy["sha256"]}
    return client.post("/api/drafts", json=body, headers=headers).json()["id"]


def audit_outcomes(settings: Settings, draft_id: str) -> list[str]:
    with sqlite3.connect(settings.data_dir / "swag-ui.sqlite3") as conn:
        rows = conn.execute("SELECT outcome FROM audit WHERE draft_id=?", (draft_id,))
        return [row[0] for row in rows]


@pytest.fixture
def no_docker(monkeypatch):
    def unavailable():
        raise docker.errors.DockerException("no socket")

    monkeypatch.setattr("backend.app.swag.docker_client", unavailable)


def test_authenticated_draft_flow_and_path_denial(tmp_path: Path, no_docker) -> None:
    proxy_dir = make_proxy(tmp_path)
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/proxies/one.subdomain.conf").status_code == 401
        anonymous = client.get("/api/session").json()
        token = anonymous["csrf_token"]
        assert (
            client.post("/api/login", json={"password": settings.admin_password}).status_code == 403
        )
        login_response = client.post(
            "/api/login",
            json={"password": settings.admin_password},
            headers={"X-CSRF-Token": token},
        )
        assert login_response.status_code == 200
        token = login_response.json()["csrf_token"]
        proxy = client.get("/api/proxies/one.subdomain.conf").json()
        assert client.get("/api/proxies/%2E%2E%2Fsecret.conf").status_code in {400, 404}
        body = {"name": proxy["name"], "content": "edited\n", "base_hash": proxy["sha256"]}
        assert client.post("/api/drafts", json=body).status_code == 403
        draft = client.post(
            "/api/drafts",
            json=body,
            headers={"X-CSRF-Token": token},
        )
        assert draft.status_code == 200
        assert (proxy_dir / proxy["name"]).read_text() == proxy["content"]
        assert client.get("/api/drafts/" + draft.json()["id"]).status_code == 200
        assert (
            client.post(
                "/api/drafts/" + draft.json()["id"] + "/apply",
                json={},
                headers={"X-CSRF-Token": token},
            ).status_code
            == 200
        )
        preview = client.post(
            "/api/ai/preview",
            json={"excerpt": "api_key=topsecret", "question": "token=questionsecret"},
            headers={"X-CSRF-Token": token},
        )
        assert preview.status_code == 200
        assert "topsecret" not in preview.json()["redacted_excerpt"]
        assert "questionsecret" not in preview.json()["redacted_question"]


def test_overview_and_apply_without_docker(tmp_path: Path, no_docker) -> None:
    proxy_dir = make_proxy(tmp_path)
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft_id = create_draft(client, headers)

        apply = client.post(f"/api/drafts/{draft_id}/apply", json={}, headers=headers)
        overview = client.get("/api/overview")

    assert apply.status_code == 200
    assert apply.json() == {"status": "blocked", "message": "SWAG preflight unavailable"}
    assert overview.status_code == 200
    assert overview.json()["swag"] == {"state": "unavailable", "auto_reload": "unknown"}
    assert overview.json()["proxies"] == [{"name": "one.subdomain.conf", "active": None}]
    assert (proxy_dir / "one.subdomain.conf").read_text() == ORIGINAL
    assert audit_outcomes(settings, draft_id) == ["blocked"]


def test_apply_passes_settings_to_swag(tmp_path: Path, monkeypatch) -> None:
    make_proxy(tmp_path)
    settings = make_settings(tmp_path, swag_container_name="swag-test")
    seen: dict = {}

    def fake_activate(name: str, content: str, base_hash: str, **kwargs) -> dict:
        seen.update(kwargs, name=name, content=content)
        return {"status": "reload_requested", "message": "ok"}

    monkeypatch.setattr("backend.app.swag.activate", fake_activate)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft_id = create_draft(client, headers)

        apply = client.post(f"/api/drafts/{draft_id}/apply", json={}, headers=headers)

    assert apply.status_code == 200
    assert apply.json()["status"] == "reload_requested"
    assert seen["name"] == "one.subdomain.conf"
    assert seen["content"] == "edited\n"
    assert seen["proxy_dir"] == settings.proxy_dir
    assert seen["backup_dir"] == settings.backup_dir
    assert seen["swag_name"] == "swag-test"
    assert audit_outcomes(settings, draft_id) == ["reload_requested"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_data_dir_fails_fast(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o555)
    try:
        with pytest.raises(ValueError, match=r"not writable by uid \d+"):
            create_app(make_settings(tmp_path, data_dir=data))
    finally:
        data.chmod(0o755)


def test_settings_read_swag_targets_from_env(monkeypatch) -> None:
    monkeypatch.setenv("SWAG_CONTAINER_NAME", "swag-test")
    monkeypatch.setenv("TAILSCALE_CONTAINER_NAME", "")
    monkeypatch.setenv("SWAG_UI_DATA_DIR", "/srv/data")
    monkeypatch.delenv("SWAG_UI_BACKUP_DIR", raising=False)
    monkeypatch.delenv("SWAG_CERT_DIR", raising=False)

    settings = Settings.from_env()

    assert settings.swag_container_name == "swag-test"
    assert settings.tailscale_container_name is None
    assert settings.backup_dir == Path("/srv/data/backups")
    assert settings.cert_dir == Path("/swag/letsencrypt/live")


def test_healthz_skips_host_check_but_api_does_not(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, proxy_dir=tmp_path, allowed_hosts=("swag-ui.example.com",))
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8080") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/session").status_code == 400
        assert client.get("/healthz/").status_code == 400
    with TestClient(create_app(settings), base_url="http://swag-ui.example.com") as client:
        assert client.get("/api/session").status_code == 200


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_unwritable_database_file_fails_fast(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    database = data / "swag-ui.sqlite3"
    database.write_bytes(b"")
    database.chmod(0o444)
    with pytest.raises(ValueError, match=r"swag-ui\.sqlite3 is not writable by uid \d+"):
        create_app(make_settings(tmp_path, data_dir=data))


def post_new_draft(client: TestClient, headers: dict, name: str):
    body = {"name": name, "content": "server {\n}\n", "base_hash": ""}
    return client.post("/api/drafts", json=body, headers=headers)


def test_new_draft_diff_is_all_additions(tmp_path: Path, no_docker) -> None:
    proxy_dir = make_proxy(tmp_path)
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft = post_new_draft(client, headers, "new.subdomain.conf")

    assert draft.status_code == 200
    assert draft.json()["diff"].splitlines() == [
        "--- live/new.subdomain.conf",
        "+++ draft/new.subdomain.conf",
        "@@ -0,0 +1,2 @@",
        "+server {",
        "+}",
    ]
    assert not (proxy_dir / "new.subdomain.conf").exists()


@pytest.mark.parametrize("kind", ["file", "broken symlink"])
def test_new_draft_for_existing_file_conflicts(tmp_path: Path, kind: str) -> None:
    proxy_dir = make_proxy(tmp_path)
    name = "one.subdomain.conf"
    if kind == "broken symlink":
        name = "two.subdomain.conf"
        (proxy_dir / name).symlink_to(tmp_path / "nowhere")
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft = post_new_draft(client, headers, name)

    assert draft.status_code == 409
    assert "already exists" in draft.json()["detail"]


def test_new_draft_needs_subdomain_name(tmp_path: Path) -> None:
    make_proxy(tmp_path)
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft = post_new_draft(client, headers, "x.conf")

    assert draft.status_code == 409
    assert ".subdomain.conf" in draft.json()["detail"]


def test_new_draft_rejects_unsafe_name(tmp_path: Path) -> None:
    make_proxy(tmp_path)
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        draft = post_new_draft(client, headers, "../x.subdomain.conf")

    assert draft.status_code == 404


class FakeSwag:
    """A SWAG container that accepts every configuration and reports what it loaded."""

    def __init__(self, attrs: dict, proxy_dir: Path):
        self.attrs = attrs | {"Config": {"Env": ["SWAG_AUTORELOAD=false"]}}
        self.proxy_dir = proxy_dir

    def reload(self) -> None:
        pass

    def exec_run(self, args: list[str], demux: bool = False) -> SimpleNamespace:
        loaded = "".join(
            f"# configuration file /config/nginx/proxy-confs/{path.name}:\n"
            for path in self.proxy_dir.glob("*.conf")
        )
        return SimpleNamespace(exit_code=0, output=loaded.encode() if args[-1] == "-T" else b"")


class ApiDocker(FakeClient):
    """The fake Docker client, plus closing and an optionally working SWAG."""

    def __init__(self, *containers: dict, proxy_dir: Path | None = None):
        super().__init__(*containers)
        self.proxy_dir = proxy_dir
        self.opened = self.closed = 0

    def get(self, name: str):
        found = super().get(name)
        if name == "swag" and self.proxy_dir:
            return FakeSwag(found.attrs, self.proxy_dir)
        return found

    def close(self) -> None:
        self.closed += 1


def use_docker(monkeypatch, client: ApiDocker) -> ApiDocker:
    def connect() -> ApiDocker:
        client.opened += 1
        return client

    monkeypatch.setattr("backend.app.swag.docker_client", connect)
    return client


def wiki(**options) -> dict:
    return inspect("wiki", bindings={"3000/tcp": [binding("8300")]}, **options)


def plan_body(**overrides) -> dict:
    return {"subdomain": "docs", "container": "wiki", "access": "public"} | overrides


@pytest.fixture
def publishing(tmp_path: Path):
    """A signed-in client and its CSRF headers, with publishing fully configured."""
    make_proxy(tmp_path)
    settings = make_settings(
        tmp_path, domain="example.com", server_address="192.168.1.10", tailnet="tail1234.ts.net"
    )
    with TestClient(create_app(settings)) as client:
        yield client, login(client, settings)


def test_publish_routes_need_sign_in(tmp_path: Path, monkeypatch) -> None:
    make_proxy(tmp_path)
    docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))
    with TestClient(create_app(make_settings(tmp_path))) as client:
        assert client.get("/api/containers").status_code == 401
        assert client.post("/api/publish/plan", json=plan_body()).status_code == 401
    assert docker_fake.opened == 0


def test_publish_plan_needs_csrf(publishing, monkeypatch) -> None:
    client, _headers = publishing
    docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))

    response = client.post("/api/publish/plan", json=plan_body())

    assert response.status_code == 403
    assert docker_fake.opened == 0


def test_containers_are_listed_with_the_publishing_settings(publishing, monkeypatch) -> None:
    client, _headers = publishing
    docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))

    response = client.get("/api/containers")

    assert response.status_code == 200
    assert response.json() == {
        "containers": [{"name": "wiki", "state": "running", "image": "example/app:latest"}],
        "domain": "example.com",
        "tailnet": "tail1234.ts.net",
    }
    assert (docker_fake.opened, docker_fake.closed) == (1, 1)


@pytest.mark.parametrize(
    "error",
    [
        docker.errors.DockerException("no socket"),
        docker.errors.APIError("server error"),
        requests.exceptions.ReadTimeout("timed out"),
        requests.exceptions.ConnectionError("refused"),
        PermissionError("denied"),
    ],
)
@pytest.mark.parametrize("stage", ["connect", "call"])
def test_docker_failure_is_503_not_missing(publishing, monkeypatch, error, stage) -> None:
    client, headers = publishing

    def fail(*args, **kwargs):
        raise error

    if stage == "connect":
        monkeypatch.setattr("backend.app.swag.docker_client", fail)
    else:
        docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))
        docker_fake.api.containers = fail

    listing = client.get("/api/containers")
    planned = client.post("/api/publish/plan", json=plan_body(), headers=headers)

    for response in (listing, planned):
        assert response.status_code == 503
        assert response.json() == {"detail": "Could not check Docker. Is the socket available?"}
    if stage == "call":
        assert docker_fake.closed == docker_fake.opened == 2


PROXY_UNREADABLE = "Could not read the proxy folder. Check its mount and permissions."


@pytest.mark.parametrize("access", ["public", "private"])
def test_missing_proxy_folder_is_503_not_docker(
    publishing, tmp_path: Path, monkeypatch, access
) -> None:
    client, headers = publishing
    use_docker(monkeypatch, ApiDocker(wiki()))
    shutil.rmtree(tmp_path / "proxy-confs")

    response = client.post("/api/publish/plan", json=plan_body(access=access), headers=headers)

    assert response.status_code == 503
    assert response.json() == {"detail": PROXY_UNREADABLE}


def test_missing_swag_container_is_503_naming_the_setting(publishing, monkeypatch) -> None:
    client, headers = publishing
    docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))
    del docker_fake.by_name["swag"]

    response = client.post("/api/publish/plan", json=plan_body(), headers=headers)

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Could not find the SWAG container, swag. Set SWAG_CONTAINER_NAME to its name."
    }


@pytest.mark.parametrize(
    ("wanted", "detail"),
    [
        ("wik", "No container is named wik. Did you mean: wiki?"),
        ("zzzz", "No container is named zzzz."),
    ],
)
def test_missing_container_is_404(publishing, monkeypatch, wanted, detail) -> None:
    client, headers = publishing
    use_docker(monkeypatch, ApiDocker(wiki()))

    response = client.post("/api/publish/plan", json=plan_body(container=wanted), headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": detail}


def test_missing_container_suggests_at_most_five(publishing, monkeypatch) -> None:
    client, headers = publishing
    use_docker(monkeypatch, ApiDocker(*(inspect(f"app{number}") for number in range(8))))

    response = client.post("/api/publish/plan", json=plan_body(container="app"), headers=headers)

    suggested = response.json()["detail"].partition("Did you mean: ")[2]
    assert len(suggested.removesuffix("?").split(", ")) == 5


def test_publish_error_is_409_with_its_text(publishing, monkeypatch) -> None:
    client, headers = publishing
    use_docker(monkeypatch, ApiDocker(wiki()))

    response = client.post("/api/publish/plan", json=plan_body(subdomain="one"), headers=headers)

    assert response.status_code == 409
    assert response.json() == {"detail": "one.subdomain.conf already exists."}


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"subdomain": None}, "subdomain"),
        ({"subdomain": "s" * 254}, "subdomain"),
        ({"container": "c" * 256}, "container"),
        ({"access": "a" * 17}, "access"),
        ({"port": "hunter2"}, "port"),
        ({"protocol": "p" * 17}, "protocol"),
        ({"address": "h" * 254}, "address"),
        ({"address": "hunter2\ud800"}, "address"),
    ],
)
def test_invalid_input_is_422_naming_the_field(publishing, monkeypatch, overrides, field) -> None:
    client, headers = publishing
    docker_fake = use_docker(monkeypatch, ApiDocker(wiki()))
    body = json.dumps(plan_body(**overrides))

    response = client.post("/api/publish/plan", content=body, headers=headers | JSON_TYPE)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith(f"{field}: ")
    assert str(overrides[field]) not in detail
    assert "hunter2" not in response.text
    assert docker_fake.opened == 0


@pytest.mark.parametrize(
    ("body", "start"),
    [
        ('{"password": ["hunter2"]}', "password: "),
        ('{"passwrd": "hunter2"}', "password: "),
        ('["hunter2"]', "body: "),
        ('{"password": "hunter2"', "body: "),
    ],
)
def test_invalid_login_is_422_without_the_password(tmp_path: Path, body: str, start: str) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as client:
        token = client.get("/api/session").json()["csrf_token"]

        response = client.post(
            "/api/login", content=body, headers={"X-CSRF-Token": token} | JSON_TYPE
        )

    assert response.status_code == 422
    assert list(response.json()) == ["detail"]
    assert response.json()["detail"].startswith(start)
    assert "hunter2" not in response.text


def test_public_flow_end_to_end(publishing, tmp_path: Path, monkeypatch) -> None:
    client, headers = publishing
    proxy_dir = tmp_path / "proxy-confs"
    use_docker(monkeypatch, ApiDocker(wiki(), proxy_dir=proxy_dir))

    planned = client.post("/api/publish/plan", json=plan_body(), headers=headers)
    assert planned.status_code == 200
    plan = planned.json()
    assert plan["status"] == "ready"
    assert not (proxy_dir / plan["name"]).exists()

    body = {"name": plan["name"], "content": plan["content"], "base_hash": ""}
    draft = client.post("/api/drafts", json=body, headers=headers)
    assert draft.status_code == 200
    applied = client.post(f"/api/drafts/{draft.json()['id']}/apply", json={}, headers=headers)
    overview = client.get("/api/overview")

    assert applied.json()["status"] == "reload_requested"
    assert (proxy_dir / "docs.subdomain.conf").read_text() == plan["content"]
    assert {"name": "docs.subdomain.conf", "active": True} in overview.json()["proxies"]


def test_no_environment_in_responses(publishing, monkeypatch) -> None:
    client, headers = publishing
    container = wiki()
    container["Config"]["Env"] = ["SECRET=hunter2"]
    use_docker(monkeypatch, ApiDocker(container))

    responses = [client.get("/api/containers")] + [
        client.post("/api/publish/plan", json=plan_body(access=access), headers=headers)
        for access in ("public", "private")
    ]

    for response in responses:
        assert response.status_code == 200
        assert "hunter2" not in response.text
        assert "SECRET" not in response.text
