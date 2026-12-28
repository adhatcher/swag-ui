import os
from pathlib import Path

import pytest

from backend.app.files import MAX_CONFIG_BYTES, SAMPLE_PATTERN, InvalidProxyFile, read_text
from backend.app.proxyconf import (
    Route,
    Sample,
    normalise_subdomain,
    parse_sample,
    render,
    serving_file,
)
from backend.app.settings import Settings
from backend.tests.test_api import make_settings

SAMPLE = """## Version 2025/07/18
# make sure that your dns has a cname set for radarr

server {
    listen 443 ssl;

    server_name radarr.*;
    #server_name old.*;

    include /config/nginx/ssl.conf;
    add_header X-Custom "kept; as is";

    location / {
        set $upstream_app radarr;
        set $upstream_port 7878;
        set $upstream_proto http;
        proxy_pass $upstream_proto://$upstream_app:$upstream_port;
    }

    location ~ (/radarr)?/api {
        set $upstream_app radarr;
        set $upstream_port 7878; # api
        set $upstream_proto http;
        proxy_pass $upstream_proto://$upstream_app:$upstream_port;
    }
}
"""


def test_subdomain_is_normalised() -> None:
    assert normalise_subdomain(" Wiki.example.com ", "example.com") == "wiki"
    assert normalise_subdomain("wiki.EXAMPLE.com", "Example.com") == "wiki"
    assert normalise_subdomain("Wiki", None) == "wiki"
    assert normalise_subdomain("a" * 63, None) == "a" * 63
    for value in ["a.b", "-x", "x-", "", "x_y", "a;b", "a" * 64, "wiki\nx"]:
        with pytest.raises(ValueError):
            normalise_subdomain(value, "example.com")


def test_render_standard_layout() -> None:
    text = render("wiki.example.com", Route("http", "wikijs3", 3000), None)

    for expected in [
        "server_name wiki.example.com;",
        "set $upstream_app wikijs3;",
        "set $upstream_port 3000;",
        "set $upstream_proto http;",
        "include /config/nginx/ssl.conf;",
        "include /config/nginx/proxy.conf;",
        "include /config/nginx/resolver.conf;",
        "client_max_body_size 0;",
        "proxy_pass $upstream_proto://$upstream_app:$upstream_port;",
    ]:
        assert expected in text


def test_render_sample_replaces_only_route_lines() -> None:
    sample = parse_sample(SAMPLE)
    assert sample == Sample(SAMPLE, "http", 7878)

    text = render("films.example.com", Route("https", "192.168.1.10", 7879), sample)

    expected = (
        SAMPLE.replace("server_name radarr.*;", "server_name films.example.com;")
        .replace("upstream_app radarr;", "upstream_app 192.168.1.10;")
        .replace("upstream_port 7878;", "upstream_port 7879;")
        .replace("upstream_proto http;", "upstream_proto https;")
    )
    assert text == expected


def test_render_keeps_regex_and_wildcard_names() -> None:
    extra = r""" "~^[0-9]{1,10}\.radarr\..*$" *.example.com;"""
    original = SAMPLE.replace("server_name radarr.*;", "server_name radarr.*" + extra)
    sample = parse_sample(original)
    assert sample is not None

    text = render("films.example.com", Route("http", "radarr", 7878), sample)

    assert text == original.replace("name radarr.* ", "name films.example.com ")


def test_render_keeps_windows_line_endings() -> None:
    original = SAMPLE.replace("\n", "\r\n")
    sample = parse_sample(original)
    assert sample is not None

    text = render("radarr.example.com", Route("http", "radarr", 7878), sample)

    assert text == original.replace("radarr.*;", "radarr.example.com;")


def test_render_brackets_ipv6_address() -> None:
    text = render("wiki.example.com", Route("http", "fd00::10", 80), None)

    assert "set $upstream_app [fd00::10];" in text


def test_render_rejects_unsafe_host() -> None:
    with pytest.raises(ValueError):
        render("a.example.com; include /x", Route("http", "wiki", 80), None)


@pytest.mark.parametrize(
    "text",
    [
        SAMPLE.replace("upstream_port 7878; # api", "upstream_port 7879;"),
        SAMPLE.replace("server_name radarr.*;", "server_name radarr.* sonarr.*;"),
        SAMPLE.replace("server_name radarr.*;", "server_name <container_name>.*;"),
        "server {\n    server_name radarr.*;\n    return 301 https://example.com;\n}\n",
        SAMPLE.replace("upstream_port 7878", "upstream_port <port>"),
        SAMPLE.replace("upstream_proto http;", "upstream_proto <http/https>;"),
    ],
    ids=["two-ports", "two-names", "placeholder", "no-upstream", "bad-port", "bad-proto"],
)
def test_unusable_samples(text: str) -> None:
    assert parse_sample(text) is None


def test_serving_file(tmp_path: Path) -> None:
    def write(name: str, server_name: str) -> None:
        (tmp_path / name).write_text(f"server {{\n    {server_name}\n}}\n")

    write("a.subdomain.conf", "#server_name wiki.*;\n    server_name wiki2.* *.example.com;")
    write("b.subdomain.conf", r"server_name ~^wiki\.example\.com$;")
    write("c.subdomain.conf", r'server_name b.* "~^[0-9]{1,3}\.b\..*$";')
    assert serving_file(tmp_path, "b", "example.com")[0] == "c.subdomain.conf"
    write("x.subdomain copy.conf", "server_name wiki.*;")
    write("y.conf", "server_name wiki.*;")
    (tmp_path / "bad.subdomain.conf").write_bytes(b"\xff server_name wiki.*;")
    assert serving_file(tmp_path, "wiki", "example.com")[0] is None
    assert serving_file(tmp_path, "wiki", "example.com")[1] == ["bad.subdomain.conf"]

    write("wikijs.subdomain.conf", "server_name other.* wiki.*;")
    assert serving_file(tmp_path, "wiki", "example.com")[0] == "wikijs.subdomain.conf"

    write("wikijs.subdomain.conf", "server_name\n        WIKI.example.com;")
    assert serving_file(tmp_path, "wiki", "example.com")[0] == "wikijs.subdomain.conf"

    for quoted in ['"wiki.example.com"', "'wiki.example.com'", "other.* 'Wiki.*'"]:
        write("wikijs.subdomain.conf", f"server_name {quoted};")
        assert serving_file(tmp_path, "wiki", "example.com")[0] == "wikijs.subdomain.conf"

    (tmp_path / "wikijs.subdomain.conf").rename(tmp_path / "wikijs.subfolder.conf")
    assert serving_file(tmp_path, "wiki", "example.com")[0] == "wikijs.subfolder.conf"


@pytest.mark.parametrize(
    "name", ["wiki copy.subdomain.conf", "app(1).subdomain.conf", "_x.subfolder.conf"]
)
def test_serving_file_scans_every_name_nginx_loads(tmp_path: Path, name: str) -> None:
    (tmp_path / f".{name}").write_text("server_name wiki.*;\n")
    assert serving_file(tmp_path, "wiki", "example.com")[0] is None

    (tmp_path / name).write_text("server_name wiki.*;\n")
    assert serving_file(tmp_path, "wiki", "example.com")[0] == name


def test_serving_file_follows_symlinks_without_blocking(tmp_path: Path) -> None:
    proxy_dir = tmp_path / "proxy-confs"
    proxy_dir.mkdir()
    os.mkfifo(proxy_dir / "a.subdomain.conf")
    (proxy_dir / "b.subdomain.conf").symlink_to(tmp_path / "gone")
    (proxy_dir / "c.subdomain.conf").mkdir()
    assert serving_file(proxy_dir, "wiki", "example.com")[0] is None

    (tmp_path / "shared").write_text("server_name wiki.*;\n")
    (proxy_dir / "d.subdomain.conf").symlink_to(tmp_path / "shared")
    assert serving_file(proxy_dir, "wiki", "example.com")[0] == "d.subdomain.conf"


def test_serving_file_names_files_it_cannot_check(tmp_path: Path) -> None:
    (tmp_path / "a.subdomain.conf").write_bytes(b"\xff")
    (tmp_path / "b.subfolder.conf").write_text("#" * (MAX_CONFIG_BYTES + 1))
    (tmp_path / "c.subdomain.conf").symlink_to(tmp_path / "gone")
    (tmp_path / "ignored.conf").write_bytes(b"\xff")
    unchecked = ["a.subdomain.conf", "b.subfolder.conf", "c.subdomain.conf"]
    assert serving_file(tmp_path, "wiki", "example.com") == (None, unchecked)

    (tmp_path / "aa.subdomain.conf").write_text("server_name wiki.*;\n")
    assert serving_file(tmp_path, "wiki", "example.com") == ("aa.subdomain.conf", unchecked)


def test_route_rejects_injection() -> None:
    for protocol, address, port in [
        ("http", "a; include /x", 80),
        ("http", "fe80::1%; include /x", 80),
        ("http", "wiki\n", 80),
        ("http", "", 80),
        ("http", "wiki", 0),
        ("http", "wiki", 65536),
        ("ftp", "wiki", 80),
    ]:
        with pytest.raises(ValueError):
            Route(protocol, address, port)
    assert Route("https", "my_app.1", 65535).port == 65535


def test_read_text_reads_only_listed_samples(tmp_path: Path) -> None:
    (tmp_path / "radarr.subdomain.conf.sample").write_text(SAMPLE)
    (tmp_path / "link.subdomain.conf.sample").symlink_to(tmp_path / "radarr.subdomain.conf.sample")

    assert read_text(tmp_path, "radarr.subdomain.conf.sample", SAMPLE_PATTERN) == SAMPLE
    with pytest.raises(OSError):
        read_text(tmp_path, "link.subdomain.conf.sample", SAMPLE_PATTERN)
    with pytest.raises(FileNotFoundError):
        read_text(tmp_path, "missing.subdomain.conf.sample", SAMPLE_PATTERN)
    with pytest.raises(InvalidProxyFile):
        read_text(tmp_path, "../radarr.subdomain.conf.sample", SAMPLE_PATTERN)


def test_optional_publish_settings(tmp_path: Path, monkeypatch) -> None:
    names = ["SWAG_UI_DOMAIN", "SWAG_UI_SERVER_ADDRESS", "SWAG_UI_TAILNET"]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert (settings.domain, settings.server_address, settings.tailnet) == (None, None, None)

    for name, value in zip(names, ["example.com", "192.168.1.10", "tail1234.ts.net"], strict=True):
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert settings.domain == "example.com"
    assert settings.server_address == "192.168.1.10"
    assert settings.tailnet == "tail1234.ts.net"
    make_settings(tmp_path, server_address="fd00::10").validate()
    make_settings(
        tmp_path, domain="example.com", server_address="tower", tailnet="tail1234.ts.net"
    ).validate()

    for field, name in zip(["domain", "server_address", "tailnet"], names, strict=True):
        with pytest.raises(ValueError, match=name):
            make_settings(tmp_path, **{field: "exa mple"}).validate()
