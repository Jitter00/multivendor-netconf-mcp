"""examples/netbox_to_devices.py, against a server that answers as NetBox's API does."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from multivendor_netconf_mcp import core

spec = importlib.util.spec_from_file_location(
    "netbox_to_devices", Path(__file__).parents[1] / "examples" / "netbox_to_devices.py")
example = importlib.util.module_from_spec(spec)
spec.loader.exec_module(example)


def device(name, slug, ip4=None, ip6=None, oob=None):
    ip = lambda value: {"address": value} if value else None   # noqa: E731
    return {"name": name, "platform": {"slug": slug} if slug else None,
            "primary_ip4": ip(ip4), "primary_ip6": ip(ip6), "oob_ip": ip(oob)}


DEVICES = [device("eos1", "arista-eos", ip4="172.31.98.11/24"),
           device("xe1", "cisco-ios-xe", ip6="2001:db8::21/64"),
           device("xr1", "ios-xr", oob="192.0.2.31/24"),
           device("srx1", "juniper-junos", ip4="192.0.2.41/24"),
           device("nexus1", "cisco-nx-os", ip4="192.0.2.51/24"),
           device("bare", "eos")]


@pytest.fixture
def netbox(monkeypatch):
    """Two pages of devices; records what it was asked."""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers["Authorization"]))
            first = "offset" not in self.path
            base = f"http://127.0.0.1:{server.server_port}"
            body = {"count": len(DEVICES),
                    "next": f"{base}/api/dcim/devices/?limit=3&offset=3" if first else None,
                    "results": DEVICES[:3] if first else DEVICES[3:]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("NETBOX_URL", f"http://127.0.0.1:{server.server_port}/")
    monkeypatch.setenv("NETBOX_TOKEN", "0123abcd")
    yield asked
    server.shutdown()


def test_the_device_list_is_written_from_netbox(netbox, tmp_path, capsys):
    login = tmp_path / "login.json"
    login.write_text(json.dumps({"username": "netconf", "password_env": "ROUTER_PASSWORD",
                                 "devices": {"eos1": {"host_key_check": False}}}))
    out = tmp_path / "devices.json"
    example.main(["-o", str(out), "--login", str(login), "--filter", "tag=mcp"])
    written = json.loads(out.read_text())
    assert written == {
        "eos1": {"host": "172.31.98.11", "platform": "eos", "username": "netconf",
                 "password_env": "ROUTER_PASSWORD", "host_key_check": False},
        "xe1": {"host": "2001:db8::21", "platform": "iosxe", "username": "netconf",
                "password_env": "ROUTER_PASSWORD"},
        "xr1": {"host": "192.0.2.31", "platform": "iosxr", "username": "netconf",
                "password_env": "ROUTER_PASSWORD"},
        "srx1": {"host": "192.0.2.41", "platform": "junos", "username": "netconf",
                 "password_env": "ROUTER_PASSWORD"}}
    assert out.stat().st_mode & 0o777 == 0o600
    errors = capsys.readouterr().err
    assert "nexus1: platform 'cisco-nx-os' is not in the map" in errors
    assert "bare: no primary or out-of-band address" in errors
    # Both pages were read, with the filter, the token and only the fields needed.
    assert len(netbox) == 2 and netbox[0][1] == "Token 0123abcd"
    assert "tag=mcp" in netbox[0][0] and "fields=name%2Cplatform" in netbox[0][0]
    # The server reads what was written.
    for entry in written.values():
        assert entry["platform"] in core.PLATFORMS


def test_an_unchanged_list_is_not_written_again(netbox, tmp_path, capsys):
    login = tmp_path / "login.json"
    login.write_text('{"username": "netconf"}')
    out = tmp_path / "devices.json"
    arguments = ["-o", str(out), "--login", str(login), "--platform", "cisco-nx-os=iosxe"]
    example.main(arguments)
    first = out.stat().st_mtime_ns
    example.main(arguments)
    assert out.stat().st_mtime_ns == first and "unchanged" in capsys.readouterr().err
    assert json.loads(out.read_text())["nexus1"]["platform"] == "iosxe"


def test_a_netbox_4_5_token_is_sent_as_bearer(netbox, tmp_path, monkeypatch):
    monkeypatch.setenv("NETBOX_TOKEN", "nbt_abc.def")
    login = tmp_path / "login.json"
    login.write_text("{}")
    example.main(["-o", str(tmp_path / "d.json"), "--login", str(login)])
    assert netbox[0][1] == "Bearer nbt_abc.def"
