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


timeouts = []


@pytest.fixture
def routers(server, monkeypatch):
    """Two routers whose commands are answered here; the calls made are kept."""
    calls = []
    timeouts.clear()
    monkeypatch.setitem(core.DEVICES, "j1", {"host": "192.0.2.1", "platform": "junos",
                                             "username": "u"})
    monkeypatch.setitem(core.DEVICES, "x1", {"host": "192.0.2.2", "platform": "iosxe",
                                             "username": "u", "password": "p"})

    def command(router, command, format="text", timeout=60):
        calls.append((router, command, format))
        if "broken" in command:
            raise RuntimeError(f"Connection error to {router}: refused")
        timeouts.append(timeout)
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
    assert asked == [("j1", "", "set", -1, 60), ("j1", "", "xml", 1, 60)]
    assert server.get_config("x1", format="set").startswith("Error on x1")
    assert server.get_config("x1", compare_rollback=0).startswith("Error on x1")
    assert server.get_config("j1", format="yaml").startswith("Error: format")


def test_a_call_can_give_the_router_longer_to_answer(server, routers):
    server.execute_command("j1", "show route")
    server.execute_command("x1", "show ip route", timeout=300)
    assert timeouts == [60, 300]
    for bad in (0, -1, 601):
        assert server.execute_command("j1", "show route", timeout=bad).startswith("Error: timeout")
        assert server.get_config("j1", timeout=bad).startswith("Error: timeout")
        assert server.get_state("x1", "<x/>", timeout=bad).startswith("Error: timeout")
    assert len(routers) == 2


def test_a_batch_runs_the_command_on_every_router_named(server, routers):
    answer = server.execute_command_batch(["j1", "x1", "j1"], "show version", include="lo0",
                                          timeout=90)
    assert answer == "=== j1 ===\nlo0        up    up\n\n=== x1 ===\nlo0        up    up"
    assert sorted(routers) == [("j1", "show version", "text"), ("x1", "show version", "text")]
    assert timeouts == [90, 90]
    assert server.execute_command_batch([], "show version") == "Error: router_names is empty."


def test_one_routers_failure_does_not_stop_a_batch(server, routers):
    answer = server.execute_command_batch(["j1", "nowhere"], "show broken")
    assert answer == ("=== j1 ===\nError on j1: Connection error to j1: refused\n\n"
                      "=== nowhere ===\nError on nowhere: Router nowhere is not in the device "
                      "list.")
    answer = server.execute_command_batch(["j1", "x1"], "show version | tee flash:x")
    assert answer.count("Error: pipes are not accepted") == 2 and len(routers) == 1


def test_a_batch_runs_show_commands_only_when_read_only(server, routers, monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    assert "read-only" in server.execute_command_batch(["j1"], "request system reboot")
    assert routers == []


def test_calls_for_one_router_take_their_turn_and_others_do_not_wait(server, routers,
                                                                     monkeypatch):
    import threading
    import time
    running, most, seen = {}, {}, threading.Lock()

    def command(router, command, format="text", timeout=60):
        with seen:
            running[router] = running.get(router, 0) + 1
            most[router] = max(most.get(router, 0), running[router])
            most["all"] = max(most.get("all", 0), sum(running.values()))
        time.sleep(0.05)
        with seen:
            running[router] -= 1
        return OUT

    for module in set(server.DRIVERS.values()):
        monkeypatch.setattr(module, "command", command)
    threads = [threading.Thread(target=server.execute_command, args=(router, "show version"))
               for router in ("j1", "x1", "j1", "x1")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most == {"j1": 1, "x1": 1, "all": 2}


def test_a_router_that_does_not_answer_in_time_is_an_error_that_names_it(server, routers,
                                                                         monkeypatch):
    from ncclient.operations.errors import TimeoutExpiredError
    from netmiko.exceptions import ReadTimeout

    def slow(error):
        def command(router, command, format="text", timeout=60):
            raise error
        for module in set(server.DRIVERS.values()):
            monkeypatch.setattr(module, "command", command)

    slow(TimeoutExpiredError("ncclient timed out while waiting for an rpc reply."))
    assert server.execute_command("j1", "show route", timeout=5).startswith(
        "Error on j1: no answer within 5 seconds.")
    slow(ReadTimeout("Pattern not detected"))
    assert server.execute_command("x1", "show ip route").startswith(
        "Error on x1: no answer within 60 seconds.")
    answer = server.execute_command_batch(["j1", "x1"], "show version", timeout=7)
    assert answer.count("no answer within 7 seconds") == 2
    monkeypatch.setattr(server.junos, "change", lambda *a: (_ for _ in ()).throw(
        TimeoutExpiredError("timed out")))
    assert "what it did with it is not known" in server.load_and_commit_config("j1", "set x")
