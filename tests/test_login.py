"""How a router is logged in to, and which host key it has to show."""
import getpass

import paramiko
import pytest
from netmiko import ConnectHandler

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


def test_without_a_username_the_login_is_as_ssh_would_have_it(routers, tmp_path, monkeypatch):
    empty = {"username": "", "password_env": ""}
    how = core.login(routers("r", **empty))
    assert (how["username"], how["password"]) == (getpass.getuser(), None)
    config = tmp_path / "config"
    config.write_text("Host 192.0.2.1\n  User ops\n")
    assert core.login(routers("s", **empty, ssh_config=str(config)))["username"] == "ops"
    assert core.login(routers("t", username="me", ssh_config=str(config)))["username"] == "me"
    monkeypatch.setenv("R_PASSWORD", "secret")
    with pytest.raises(ValueError, match="no username"):
        core.login(routers("u", username="", password_env="R_PASSWORD"))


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


def test_the_keys_are_the_ones_the_file_holds_for_the_host_and_port(tmp_path):
    rsa, ed = paramiko.RSAKey.generate(2048), paramiko.ECDSAKey.generate()
    file = tmp_path / "kh"
    file.write_text(line("192.0.2.1", rsa) + line("[192.0.2.2]:830", ed)
                    + line("192.0.2.3", rsa) + line("192.0.2.3", ed))

    def held(host, port, file=file):
        return {kind: key.get_base64() for kind, key in
                core.host_keys(str(file), host, port).items()}

    assert held("192.0.2.1", 830) == {"ssh-rsa": rsa.get_base64()}      # as ssh stores it
    assert held("192.0.2.2", 830) == {ed.get_name(): ed.get_base64()}
    assert held("192.0.2.2", 22) == {}
    assert held("192.0.2.3", 830) == {"ssh-rsa": rsa.get_base64(), ed.get_name(): ed.get_base64()}
    assert held("192.0.2.9", 830) == {}
    assert held("192.0.2.1", 830, tmp_path / "missing") == {}


class Session:
    """ncclient's SSH session, as far as core.connect uses it: it shows the server's key
    to the check it was given and takes the login only if the check lets it."""
    shows, seen = None, {}
    transport = None

    def __init__(self, handler):
        self._transport = self

    def get_remote_server_key(self):
        return Session.shows

    def connect(self, **kw):
        Session.seen = dict(kw, logged_in=False)
        if kw["hostkey_verify"] and not kw["unknown_host_cb"](kw["host"], "fingerprint"):
            raise AssertionError("the check has to accept or raise")
        Session.seen["logged_in"] = True


@pytest.fixture
def ssh(monkeypatch):
    class Manager:
        def __init__(self, session, handler, timeout):
            pass

        def close_session(self):
            pass

    monkeypatch.setattr(core.transport, "SSHSession", Session)
    monkeypatch.setattr(core.manager, "Manager", Manager)
    monkeypatch.setattr(core, "PAUSE", 0)
    Session.shows, Session.seen = None, {}
    return Session


def test_an_unknown_router_is_refused_before_anything_is_sent(routers, tmp_path, ssh):
    (tmp_path / "kh").write_text("")
    with pytest.raises(RuntimeError, match="host key of 192.0.2.1 is not in"):
        with core.netconf(routers("r", known_hosts=str(tmp_path / "kh"))):
            pass
    assert ssh.seen == {}


# ncclient's own connect accepts any key from the Cisco platforms.
@pytest.mark.parametrize("platform", ["junos", "iosxe", "iosxr"])
def test_a_router_showing_another_key_is_refused_before_the_login(routers, tmp_path, ssh,
                                                                  platform):
    key, other = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
    (tmp_path / "kh").write_text(line("192.0.2.1", key))
    name = routers("r", platform=platform, password="p", known_hosts=str(tmp_path / "kh"))
    ssh.shows = other
    with pytest.raises(RuntimeError, match="showed another host key"):
        with core.netconf(name):
            pass
    assert ssh.seen["logged_in"] is False
    ssh.shows = paramiko.RSAKey.generate(2048)
    with pytest.raises(RuntimeError, match="of type ssh-rsa, and .* holds only ecdsa"):
        with core.netconf(name):
            pass
    assert ssh.seen["logged_in"] is False
    ssh.shows = key
    with core.netconf(name):
        pass
    assert ssh.seen["logged_in"] is True


def test_the_session_is_given_that_login(routers, tmp_path, ssh, monkeypatch):
    key = paramiko.RSAKey.generate(2048)            # all that IOS XE has
    (tmp_path / "kh").write_text(line("192.0.2.1", key))
    ssh.shows = key
    monkeypatch.setenv("R_PASSWORD", "secret")
    with core.netconf(routers("r", known_hosts=str(tmp_path / "kh"),
                              password_env="R_PASSWORD")):
        pass
    seen = ssh.seen
    assert seen["hostkey_verify"] is True and seen["logged_in"]
    assert seen["password"] == "secret" and not seen["allow_agent"] and not seen["look_for_keys"]
    with core.netconf(routers("s", host_key_check=False)):
        pass
    seen = ssh.seen
    assert seen["hostkey_verify"] is False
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


def test_the_command_line_login_can_use_the_users_own_keys(routers, tmp_path, monkeypatch):
    asked = {}

    class Ssh:
        def send_command(self, *a, **kw):
            return "out"

        def disconnect(self):
            pass

    def connect(**kw):      # netmiko's own checks, without the connection
        asked.update(ConnectHandler(**kw, auto_connect=False)._connect_params_dict())
        return Ssh()

    monkeypatch.setattr(cisco, "ConnectHandler", connect)
    name = routers("x", platform="iosxe", username="", password_env="",
                   known_hosts=str(tmp_path / "kh"))
    assert cisco.command(name, "show version") == "out"
    assert asked["look_for_keys"] and asked["allow_agent"] and asked["password"] is None
    assert asked["username"] == getpass.getuser()
    key = tmp_path / "key"
    key.write_text("x")
    cisco.command(routers("y", platform="iosxe", key_file=str(key)), "show version")
    assert asked["key_filename"] == str(key) and not asked["allow_agent"]


def test_the_command_line_login_does_not_try_another_key_again(routers, tmp_path, monkeypatch):
    tries = []

    def refuse(**kw):
        tries.append(1)
        raise paramiko.SSHException("Host key for server '192.0.2.1' does not match: got ...")

    monkeypatch.setattr(cisco, "ConnectHandler", refuse)
    name = routers("x", platform="iosxe", password="p", known_hosts=str(tmp_path / "kh"))
    with pytest.raises(RuntimeError, match="showed another host key"):
        cisco.command(name, "show version")
    assert len(tries) == 1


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
NAME: "0/0", DESCR: "Cisco IOS-XRv 9000 Centralized Line Card"
PID: R-IOSXRV9000-LC-C , VID: V01, SN: 503BE4D5849

NAME: "0/0/0", DESCR: "N/A"
PID: PORT-1G-NIC       , VID: N/A, SN: N/A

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


def test_only_a_connection_that_is_reset_at_once_is_tried_again(routers, monkeypatch):
    from ncclient.transport.errors import AuthenticationError
    tries, clock = [], [0.0]
    monkeypatch.setattr(core, "PAUSE", 0)
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])

    def fail(error, takes):
        def connect(*a):
            tries.append(1)
            clock[0] += takes
            raise error
        monkeypatch.setattr(core, "connect", connect)
        tries.clear()
        with pytest.raises(RuntimeError, match="Connection error to r"):
            with core.netconf(routers("r", host_key_check=False)):
                pass
        return len(tries)

    assert fail(OSError("Connection reset by peer"), 0.1) == core.ATTEMPTS
    assert fail(AuthenticationError("no"), 0.1) == 1
    assert fail(OSError("key cannot be used for signing"), 60) == 1


@pytest.mark.parametrize("out,refused", [
    ("           ^\n% Invalid input detected at '^' marker.\n", True),
    ("\n                        ^\n% Invalid input detected at '^' marker.", True),
    ("% Incomplete command.\n", True),
    ("% Ambiguous command:  \"sh i\"", True),
    ("Gi2   up   up   % Invalid input detected", False),      # a description may say it
    ("interface GigabitEthernet2\n description % Invalid input\n", False),
    ("% BGP not active\n", False),                # the command ran; that is its answer
    ("Neighbor  V  AS\n10.0.2.2  4  65002", False),
])
def test_a_command_the_command_line_did_not_take_is_an_error(routers, monkeypatch, out,
                                                             refused):
    class Ssh:
        def send_command(self, *a, **kw):
            return out

        def disconnect(self):
            pass

    monkeypatch.setattr(cisco, "ConnectHandler", lambda **kw: Ssh())
    name = routers("x", platform="iosxe", password="p", host_key_check=False)
    assert cisco.command(name, "show bogus").startswith("Error on x: ") is refused
