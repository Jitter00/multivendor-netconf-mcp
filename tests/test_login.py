"""How a router is logged in to, and which host key it has to show."""
import paramiko
import pytest

from multivendor_netconf_mcp import cisco, core, junos


@pytest.fixture
def routers(monkeypatch, tmp_path):
    def add(name, **entry):
        monkeypatch.setitem(core.DEVICES, name, {"host": "192.0.2.1", "platform": "junos",
                                                 "username": "u", **entry})
        return name
    return add


def test_without_a_password_the_login_is_by_key(routers):
    how = core.login(routers("r"))
    assert how["password"] is None and how["key_file"] is None
    assert how["known_hosts"].endswith("known_hosts")


def test_a_password_can_come_from_the_environment(routers, monkeypatch):
    monkeypatch.setenv("R_PASSWORD", "secret")
    assert core.login(routers("r", password_env="R_PASSWORD"))["password"] == "secret"
    monkeypatch.delenv("R_PASSWORD")
    with pytest.raises(ValueError, match="R_PASSWORD"):
        core.login("r")
    with pytest.raises(ValueError, match="both"):
        core.login(routers("s", password="x", password_env="R_PASSWORD"))


def test_a_key_file_and_an_ssh_config_have_to_exist(routers, tmp_path):
    key = tmp_path / "id"
    key.write_text("x")
    assert core.login(routers("r", key_file=str(key)))["key_file"] == str(key)
    for field in ("key_file", "ssh_config"):
        with pytest.raises(ValueError, match=field):
            core.login(routers("s", **{field: str(tmp_path / "missing")}))


def test_the_host_key_check_is_on_unless_turned_off(routers, tmp_path):
    assert core.login(routers("r", known_hosts=str(tmp_path / "kh")))["known_hosts"] \
        == str(tmp_path / "kh")
    assert core.login(routers("s", host_key_check=False))["known_hosts"] is None


def line(host, key):
    return f"{host} {key.get_name()} {key.get_base64()}\n"


def test_the_key_is_the_one_the_file_holds_for_the_host_and_port(tmp_path):
    rsa, ed = paramiko.RSAKey.generate(2048), paramiko.ECDSAKey.generate()
    file = tmp_path / "kh"
    file.write_text(line("192.0.2.1", rsa) + line("[192.0.2.2]:830", ed)
                    + line("192.0.2.3", rsa) + line("192.0.2.3", ed))
    assert core.host_key(str(file), "192.0.2.1", 830) == rsa.get_base64()   # as ssh stores it
    assert core.host_key(str(file), "192.0.2.2", 830) == ed.get_base64()
    assert core.host_key(str(file), "192.0.2.2", 22) is None
    assert core.host_key(str(file), "192.0.2.3", 830) == ed.get_base64()    # ECDSA before RSA
    assert core.host_key(str(file), "192.0.2.9", 830) is None
    assert core.host_key(str(tmp_path / "missing"), "192.0.2.1", 830) is None


def test_an_unknown_router_is_refused_before_anything_is_sent(routers, tmp_path, monkeypatch):
    (tmp_path / "kh").write_text("")
    monkeypatch.setattr(core.manager, "connect",
                        lambda **kw: pytest.fail("connected to an unknown host"))
    with pytest.raises(RuntimeError, match="host key of 192.0.2.1 is not in"):
        with core.netconf(routers("r", known_hosts=str(tmp_path / "kh"))):
            pass


def test_the_session_is_asked_for_that_key_and_that_login(routers, tmp_path, monkeypatch):
    key = paramiko.ECDSAKey.generate()
    (tmp_path / "kh").write_text(line("192.0.2.1", key))
    seen = {}

    class Session:
        def close_session(self):
            pass

    monkeypatch.setattr(core.manager, "connect", lambda **kw: seen.update(kw) or Session())
    monkeypatch.setenv("R_PASSWORD", "secret")
    with core.netconf(routers("r", known_hosts=str(tmp_path / "kh"),
                              password_env="R_PASSWORD")):
        pass
    assert seen["hostkey_verify"] is True and seen["hostkey_b64"] == key.get_base64()
    assert seen["password"] == "secret" and not seen["allow_agent"] and not seen["look_for_keys"]
    with core.netconf(routers("s", host_key_check=False)):
        pass
    assert seen["hostkey_verify"] is False and seen["hostkey_b64"] is None
    assert seen["allow_agent"] and seen["look_for_keys"] and seen["password"] is None


def test_the_command_line_login_checks_the_same_file(routers, tmp_path, monkeypatch):
    seen = {}

    class Ssh:
        def send_command(self, *a, **kw):
            return "out"

        def disconnect(self):
            pass

    monkeypatch.setattr(cisco, "ConnectHandler", lambda **kw: seen.update(kw) or Ssh())
    name = routers("x", platform="iosxe", password="p", known_hosts=str(tmp_path / "kh"))
    assert cisco.command(name, "show version") == "out"
    assert seen["ssh_strict"] and seen["alt_host_keys"] and seen["alt_key_file"].endswith("kh")
    assert seen["password"] == "p" and seen["use_keys"] is False
    cisco.command(routers("y", platform="iosxe", password="p", host_key_check=False), "show x")
    assert seen["ssh_strict"] is False and seen["alt_host_keys"] is False


@pytest.mark.parametrize("text,braces", [
    ('set interfaces ge-0/0/0 description "x"', False),
    ("delete protocols bgp\nset system host-name r1", False),
    ("interfaces {\n    ge-0/0/0 {\n        description x;\n    }\n}", True),
    ("system {\n    host-name r1;\n}\nset system host-name r2", False),
])
def test_configuration_in_braces_is_told_from_set_commands(text, braces):
    assert junos.braces(text) is braces


XE = """Cisco IOS XE Software, Version 17.13.01a
Cisco IOS Software [Dublin], Virtual XE Software (X86_64_LINUX_IOSD-UNIVERSALK9-M), Version 17.13.1a
xe2 uptime is 2 hours, 5 minutes
cisco C8000V (VXE) processor (revision VXE) with 1978445K/3075K bytes of memory.
Processor board ID 9ESGOBARV9D
"""
XR = """Cisco IOS XR Software, Version 7.11.1 LNT
cisco IOS-XRv 9000 () processor
System uptime is 3 hours 20 minutes
NAME: "Rack 0", DESCR: "Cisco IOS-XRv 9000 Centralized Virtual Router"
PID: R-IOSXRV9000-CC   , VID: V01, SN: 4FDA2FDA6C8
hostname xr2
"""


def test_cisco_facts_are_read_from_show_commands():
    assert cisco.read_facts("iosxe", XE) == {
        "version": "17.13.01a", "model": "C8000V", "serial": "9ESGOBARV9D", "hostname": "xe2",
        "uptime": "2 hours, 5 minutes"}
    assert cisco.read_facts("iosxr", XR) == {
        "version": "7.11.1", "model": "IOS-XRv 9000", "serial": "4FDA2FDA6C8",
        "hostname": "xr2", "uptime": "3 hours 20 minutes"}
    assert cisco.read_facts("iosxe", "nothing")["version"] == ""


def test_read_only_runs_show_commands_only(server, routers, monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    monkeypatch.setattr(junos, "command", lambda *a: "out")
    assert server.execute_command(routers("r"), "show version") == "out"
    for command in ("request system reboot", "clear bgp neighbor", "showx", ""):
        assert server.execute_command("r", command).startswith("Error: this server is read-only")


def test_state_is_for_the_cisco_platforms_and_needs_a_filter(server, routers):
    assert server.get_state(routers("r"), "<x/>").startswith("Error on r: on Junos")
    assert server.get_state(routers("x", platform="iosxe"), " ").startswith("Error: filter_xml")
