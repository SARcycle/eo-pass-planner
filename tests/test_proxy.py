"""Proxy selection and the Windows login on the proxy (adapted from automatiic)."""

import json
import socket
import sys
import threading
import urllib.request

import pytest

from eo_pass_planner import proxy
from eo_pass_planner.cli import main


def test_bypass():
    pats = [".admin.ch", "localhost"]
    assert proxy.bypass("data.geo.admin.ch", pats)
    assert proxy.bypass("admin.ch", pats)
    assert proxy.bypass("localhost", pats)
    assert not proxy.bypass("celestrak.org", pats)
    assert not proxy.bypass("evil-admin.ch", pats)
    assert proxy.bypass("anything", ["*"])


def write_config(path):
    path.write_text(json.dumps({
        "proxies": [{"name": "off", "url": "http://a:1", "enabled": False},
                    {"name": "main", "url": "http://proxy.example.ch:8080"}],
        "no_proxy": ["localhost", ".admin.ch"]}))
    return path


def test_setup_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy.urllib.request, "getproxies",
                        lambda: {"https": "http://sys:3128", "ftp": "x"})
    monkeypatch.setattr(proxy, "default_proxy_configs", lambda: [tmp_path / "missing.json"])
    net = proxy.setup()
    assert net.proxies == {"https": "http://sys:3128"} and net.login
    assert "Windows settings" in net.source

    cfg = write_config(tmp_path / "proxy_config.json")
    for net in (proxy.setup(proxy_config=cfg),                  # given explicitly
                (monkeypatch.setattr(proxy, "default_proxy_configs", lambda: [cfg]),
                 proxy.setup())[1]):                             # found at a default place
        assert net.proxies["https"] == "http://proxy.example.ch:8080"
        assert net.source == str(cfg)
        assert net.no_proxy == ["localhost", ".admin.ch"]
        assert net.opener("https://x.admin.ch/") is net.direct
        assert net.opener("https://celestrak.org/") is net.via_proxy

    net = proxy.setup(proxy="http://explicit:8080", login=False)
    assert net.proxies["https"] == "http://explicit:8080" and not net.login
    assert proxy.setup(proxy="none").proxies == {}
    with pytest.raises(FileNotFoundError):
        proxy.setup(proxy_config=tmp_path / "nope.json")


def test_default_place_is_user_config_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert proxy.default_proxy_configs() == [tmp_path / "eo-pass-planner" / "proxy_config.json"]


@pytest.fixture
def fake_proxy():
    """Proxy that records CONNECT requests and answers 407 without a Negotiate header."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    seen = []

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head = data.decode("latin-1")
                seen.append(head)
                code = b"502 Bad Gateway" if "Proxy-Authorization: Negotiate" in head \
                    else b"407 Proxy authentication required"
                conn.sendall(b"HTTP/1.1 " + code + b"\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}", seen
    srv.close()
    proxy.configure(proxy="none")


def fetch():
    req = urllib.request.Request("https://celestrak.org/x")
    with pytest.raises(OSError) as exc:
        proxy.urlopen(req, timeout=5)
    return str(exc.value)


def test_negotiate_token_in_connect(fake_proxy, monkeypatch):
    url, seen = fake_proxy
    monkeypatch.setattr(proxy, "negotiate_token", lambda host: "")
    proxy.configure(proxy=url)
    assert "407" in fetch()

    calls = []
    monkeypatch.setattr(proxy, "negotiate_token", lambda host: calls.append(host) or "VE9LRU4=")
    proxy.configure(proxy=url)
    assert "407" not in fetch()                     # got past the proxy login
    assert calls == ["127.0.0.1"]                    # token for the proxy host
    assert seen[-1].startswith("CONNECT celestrak.org:443")
    assert "Proxy-Authorization: Negotiate VE9LRU4=" in seen[-1]

    proxy.configure(proxy=url, login=False)
    assert "407" in fetch()


def test_netcheck_reports_login_problem(fake_proxy, monkeypatch, capsys):
    url, _ = fake_proxy
    monkeypatch.setattr(proxy, "negotiate_token", lambda host: "")
    assert main(["--netcheck", "--proxy", url]) == 1
    out = capsys.readouterr().out
    assert f"proxy {url} from --proxy" in out and "FAIL" in out and "wants a login" in out


def test_no_token_off_windows(monkeypatch):
    monkeypatch.setitem(sys.modules, "spnego", None)       # pretend it is not installed
    monkeypatch.setattr(proxy.sys, "platform", "linux")
    assert proxy.negotiate_token("proxy.example.ch") == ""


def test_proxy_config_from_environment(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "shared.json")
    monkeypatch.setattr(proxy, "default_proxy_configs", lambda: [])
    monkeypatch.setenv(proxy.ENV_PROXY_CONFIG, str(cfg))
    net = proxy.setup()
    assert net.proxies["https"] == "http://proxy.example.ch:8080" and net.source == str(cfg)

    other = tmp_path / "other.json"                   # the option wins over the variable
    other.write_text(json.dumps({"proxies": [{"url": "http://other:3128"}]}))
    assert proxy.setup(proxy_config=other).proxies["https"] == "http://other:3128"

    monkeypatch.setenv(proxy.ENV_PROXY_CONFIG, str(tmp_path / "gone.json"))
    with pytest.raises(FileNotFoundError, match=proxy.ENV_PROXY_CONFIG):
        proxy.setup()
