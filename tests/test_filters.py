"""Pipes are refused; the server filters a command's output itself."""
import pytest

from multivendor_netconf_mcp import core, filters, junos

OUT = "Interface  Admin Link\nge-0/0/0   up    up\nge-0/0/1   up    down\nlo0        up    up"


@pytest.mark.parametrize("command,piped", [
    ("show bgp summary", False),
    ("show bgp summary | match Establ", True),
    ("show configuration|display set", True),
    ('show route aspath-regex ".*(65001|65002).*"', False),
    ('show log messages | match "a|b"', True),
    ('show x "unclosed | quote', True),
])
def test_a_pipe_outside_quotes_is_a_pipe(command, piped):
    assert filters.piped(command) is piped


@pytest.mark.parametrize("how,expected", [
    ({}, OUT),
    ({"include": "GE-"}, "ge-0/0/0   up    up\nge-0/0/1   up    down"),
    ({"exclude": "down|admin"}, "ge-0/0/0   up    up\nlo0        up    up"),
    ({"include": "ge-", "exclude": "down"}, "ge-0/0/0   up    up"),
    ({"head": 1}, "Interface  Admin Link"),
    ({"tail": 1}, "lo0        up    up"),
    ({"include": "up", "tail": 1}, "lo0        up    up"),
    ({"count": True}, "Count: 4 lines"),
    ({"include": "ge-", "count": True}, "Count: 2 lines"),
    ({"include": "xe-"}, "(no lines match)"),
    ({"include": "xe-", "count": True}, "Count: 0 lines"),
    ({"head": 99}, OUT),
])
def test_the_output_is_filtered_then_cut_then_counted(how, expected):
    assert filters.shape(OUT, **how) == expected


@pytest.mark.parametrize("how", [
    {"include": "("}, {"exclude": "["}, {"include": "a" * 201}, {"head": -1}, {"tail": -2},
    {"head": 1, "tail": 1},
])
def test_a_filter_that_makes_no_sense_is_refused(how):
    with pytest.raises(ValueError):
        filters.shape(OUT, **how)


@pytest.fixture
def routers(server, monkeypatch):
    """Two routers whose commands are answered here; the calls made are kept."""
    calls = []
    monkeypatch.setitem(core.DEVICES, "j1", {"host": "192.0.2.1", "platform": "junos",
                                             "username": "u"})
    monkeypatch.setitem(core.DEVICES, "x1", {"host": "192.0.2.2", "platform": "iosxe",
                                             "username": "u", "password": "p"})

    def command(router, command, format="text"):
        calls.append((router, command, format))
        return f"Error on {router}: syntax error" if "bogus" in command else OUT

    for module in set(server.DRIVERS.values()):
        monkeypatch.setattr(module, "command", command)
    return calls


@pytest.mark.parametrize("router", ["j1", "x1"])
def test_a_piped_command_never_reaches_the_router(server, routers, router):
    for command in ("show bgp summary | match Establ", "show running-config | redirect flash:x",
                    "show version | tee bootflash:x", "show tech | file /tmp/x"):
        answer = server.execute_command(router, command)
        assert answer.startswith("Error: pipes are not accepted") and "include" in answer
    assert routers == []


def test_a_bad_filter_is_refused_before_the_command_runs(server, routers):
    assert server.execute_command("j1", "show version", include="(").startswith("Error: include")
    assert server.execute_command("j1", "show version", head=1, tail=1).startswith("Error: ")
    assert server.execute_command("j1", "show version", format="yaml").startswith("Error: ")
    assert routers == []


def test_the_tool_filters_what_the_router_returns(server, routers):
    assert server.execute_command("j1", "show interfaces terse") == OUT
    assert server.execute_command("x1", "show ip interface brief", include="lo0") \
        == "lo0        up    up"
    assert server.execute_command("j1", "show interfaces terse", count=True) == "Count: 4 lines"
    assert routers == [("j1", "show interfaces terse", "text"),
                       ("x1", "show ip interface brief", "text"),
                       ("j1", "show interfaces terse", "text")]


def test_a_routers_error_is_not_filtered_away(server, routers):
    assert server.execute_command("j1", "show bogus", include="nothing", count=True) \
        == "Error on j1: syntax error"


def test_structured_output_is_for_junos(server, routers):
    assert server.execute_command("j1", "show version", format="xml") == OUT
    assert routers == [("j1", "show version", "xml")]
    assert server.execute_command("x1", "show version", format="json").startswith("Error on x1")
    assert len(routers) == 1


def test_set_format_and_the_rollback_diff_are_for_junos(server, routers, monkeypatch):
    asked = []
    monkeypatch.setattr(junos, "config", lambda *a: asked.append(a) or "set x")
    assert server.get_config("j1", format="set") == "set x"
    assert server.get_config("j1", compare_rollback=1) == "set x"
    assert asked == [("j1", "", "set", -1), ("j1", "", "xml", 1)]
    assert server.get_config("x1", format="set").startswith("Error on x1")
    assert server.get_config("x1", compare_rollback=0).startswith("Error on x1")
    assert server.get_config("j1", format="yaml").startswith("Error: format")
