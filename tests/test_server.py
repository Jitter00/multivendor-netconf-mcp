"""The device list read again, and the HTTP transport's token."""
import json
import os

import pytest
from starlette.testclient import TestClient

from multivendor_netconf_mcp import core

ONE = {"r1": {"host": "192.0.2.1", "platform": "junos", "username": "u"}}
TOKEN = "t" * 32


@pytest.fixture
def devices(tmp_path, monkeypatch):
    """A device list in a file, as the server has it after starting."""
    file = tmp_path / "devices.json"
    monkeypatch.setattr(core, "DEVICES", {})
    monkeypatch.setattr(core, "DEVICES_FILE", str(file))
    monkeypatch.setattr(core, "DEVICES_READ", None)
    clock = [1_000_000_000]

    def write(text):
        file.write_text(text if isinstance(text, str) else json.dumps(text))
        clock[0] += 1_000_000_000           # a change is seen by the file's time
        os.utime(file, ns=(clock[0], clock[0]))
    write(ONE)
    core.refresh()
    return write


def test_a_router_added_to_the_file_is_there_at_the_next_call(server, devices):
    assert server.get_router_list() == "r1"
    devices({**ONE, "r2": {"host": "192.0.2.2", "platform": "iosxe", "username": "u"}})
    assert server.get_router_list() == "r1, r2"
    assert core.device("r2")[0]["host"] == "192.0.2.2"
    devices({"r2": {"host": "192.0.2.9", "platform": "iosxe", "username": "u"}})
    assert core.device("r2")[0]["host"] == "192.0.2.9"
    with pytest.raises(ValueError, match="r1 is not in the device list"):
        core.device("r1")


@pytest.mark.parametrize("broken", ["{not json", "[1, 2]", '{"r1": "192.0.2.1"}'])
def test_a_file_that_is_not_a_device_list_leaves_the_list_as_it_was(server, devices, capsys,
                                                                    broken):
    devices(broken)
    assert server.get_router_list() == "r1"
    assert "the device list stays as it was" in capsys.readouterr().err
    assert server.get_router_list() == "r1"
    assert capsys.readouterr().err == ""            # said once, not at every call
    devices({"r3": ONE["r1"]})
    assert server.get_router_list() == "r3"


def test_the_server_does_not_start_on_a_file_it_cannot_read(devices, monkeypatch):
    devices("{not json")
    monkeypatch.setattr(core, "DEVICES_READ", None)
    with pytest.raises(ValueError):
        core.refresh()


def test_http_needs_a_token_of_some_length(server, monkeypatch):
    for token in (None, "", "short"):
        monkeypatch.delenv(server.TOKEN_ENV, raising=False)
        if token is not None:
            monkeypatch.setenv(server.TOKEN_ENV, token)
        with pytest.raises(SystemExit, match="needs a token"):
            server.http_app("127.0.0.1", 8000)


INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"}}}
ACCEPT = {"accept": "application/json, text/event-stream"}


def test_http_answers_only_with_the_token(server, monkeypatch):
    monkeypatch.setenv(server.TOKEN_ENV, TOKEN)
    with TestClient(server.http_app("127.0.0.1", 8000), base_url="http://127.0.0.1:8000") as http:
        for headers in ({}, {"authorization": "Bearer " + "x" * 32},
                        {"authorization": TOKEN}, {"authorization": "Bearer " + TOKEN + "x"}):
            answer = http.post("/mcp", json=INITIALIZE, headers={**ACCEPT, **headers})
            assert answer.status_code == 401 and "serverInfo" not in answer.text
        answer = http.post("/mcp", json=INITIALIZE,
                           headers={**ACCEPT, "authorization": "Bearer " + TOKEN})
        assert answer.status_code == 200 and "serverInfo" in answer.text


def listed(server):
    """The tools as an MCP client is given them."""
    import anyio
    return {tool.name: tool.annotations for tool in anyio.run(server.mcp.list_tools)}


def test_every_tool_says_what_it_may_do(server):
    """All four hints, explicitly, on every tool: a client warns its user by them."""
    tools = listed(server)
    assert set(tools) == set(server.HINTS)
    for name, hints in tools.items():
        given = (hints.readOnlyHint, hints.destructiveHint, hints.idempotentHint,
                 hints.openWorldHint)
        assert all(isinstance(hint, bool) for hint in given), name
    reading = {name for name, hints in tools.items() if hints.readOnlyHint}
    assert reading == {"get_router_list", "get_config", "get_facts", "get_state"}
    assert tools["load_and_commit_config"].destructiveHint
    assert tools["execute_command"].destructiveHint     # an exec command can be a reload


def test_read_only_leaves_only_tools_that_read(server, devices, monkeypatch):
    monkeypatch.setattr(server.mcp, "run", lambda *args, **named: None)
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr("sys.argv", ["multivendor-netconf-mcp", "-f", core.DEVICES_FILE,
                                     "--read-only"])
    try:
        server.main()
        tools = listed(server)
        assert not set(server.CHANGING) & set(tools)
        assert all(hints.readOnlyHint and not hints.destructiveHint
                   for hints in tools.values())
    finally:                                # the other tests share the module's server
        for name, function in server.REGISTERED.items():
            if name in listed(server):
                server.mcp.remove_tool(name)
            server.mcp.add_tool(function, annotations=server.annotations(name))
