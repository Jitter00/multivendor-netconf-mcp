"""An MCP server for routers that are configured over NETCONF.

    multivendor-netconf-mcp -f devices.json

Its dry run is checked by the router and reported as the paths that change, and its commit
is one the router undoes by itself unless it is confirmed. It applies no rules of its own:
it commits whatever it is given.

devices.json:  {"xe1": {"host": "192.0.2.21", "platform": "iosxe",
                        "username": "netconf", "password": "..."}}
"platform" is "eos", "iosxe", "iosxr" or "junos". Optional per router: "port" (830) and "ssh_port"
(22, for show commands); "password_env", the environment variable that holds the password,
or "key_file"; without a password the login is by SSH key, from the agent or the user's own
keys. A router's host key has to be in the known_hosts file ("known_hosts" names another
one, "host_key_check": false turns the check off). The README lists every field.

A change is XML for the router's own YANG model. The server loads it into the candidate
configuration, has the router validate it, and reports what differs from the running
configuration. A timed commit is a NETCONF confirmed commit with a persist id, so that it
outlives the session that made it. Show commands go over the SSH command line.

On Junos a change may also be written as `set` and `delete` lines, the timer counts in
minutes, and a commit can carry a comment for the router's commit log. Junos makes a
pending confirmed commit permanent on any later commit, so the server refuses to commit
while one is pending. On Junos, IOS XE and IOS XR it leaves alone a candidate that holds
somebody's uncommitted work: nothing is loaded, discarded or committed then.

IOS XE does not undo every unconfirmed change when the timer runs out (17.13 leaves a change
under `router bgp` in place). For that platform the server keeps the configuration it read
before a timed commit, and starts a watchdog of its own (this file run with --watch) that
outlives the server: when the timer has run out and the change was not confirmed, it puts
back the parts of the configuration the change touched, if the router has not.

Arista EOS has no confirmed commit over NETCONF. There a timed commit carries a job for the
switch's own scheduler, which puts back a copy of the configuration when the timer runs
out; the same watchdog looks afterwards and loads the copy if the switch did not.

    multivendor-netconf-mcp -f devices.json --models

reads the YANG modules of each router's configuration model from the router itself and
keeps the keys of every list in it. Routers that announce the same modules share one
table, so each software release is read once; router names after --models limit it to
those. With them the
change list names a list entry by all of its keys. Without them the server takes an entry's
first leaf for its key.

The device list is read again when its file changes, so a router can be added without
restarting the server.

    NETCONF_MCP_TOKEN=... multivendor-netconf-mcp -f devices.json --transport http

serves MCP over HTTP at http://127.0.0.1:8000/mcp instead of standard input and output, to
clients that send the token as `Authorization: Bearer ...`.
"""
import argparse
import functools
import hmac
import inspect
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import anyio
from lxml import etree
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from ncclient.operations.errors import TimeoutExpiredError
from netmiko.exceptions import ReadTimeout

from . import cisco, core, eos, filters, junos, models, rollback

mcp = FastMCP("netconf")
DRIVERS = {"eos": eos, "junos": junos, "iosxe": cisco, "iosxr": cisco}
READ_ONLY = False       # --read-only: no tool that changes a router, and show commands only
CHANGING = ("load_and_commit_config", "confirm_commit", "rollback_commit")
BATCH = 10              # how many routers a batch talks to at a time
TOKEN_ENV, TOKEN_MIN = "NETCONF_MCP_TOKEN", 32


# What each tool may do, for an MCP client to warn its user before a call: (read only,
# destructive, idempotent, open world). Only the routers in the device list are reached, so
# no tool is open world. An exec command can be anything the login may run (clear, reload),
# so the command tools are not read only, except with --read-only, which removes the tools
# that change a router and runs show commands only. A confirm saves the configuration over
# the one the router starts with.
HINTS = {
    "get_router_list": (True, False, True, False),
    "get_config": (True, False, True, False),
    "get_facts": (True, False, True, False),
    "get_state": (True, False, True, False),
    "execute_command": (False, True, False, False),
    "execute_command_batch": (False, True, False, False),
    "load_and_commit_config": (False, True, False, False),
    "confirm_commit": (False, True, True, False),
    "rollback_commit": (False, True, True, False),
}


def annotations(name, read_only=False):
    """The tool's hints; with read_only, as the command tools are under --read-only."""
    reads, destroys, idempotent, open_world = HINTS[name]
    if read_only:
        reads, destroys = True, False
    return ToolAnnotations(readOnlyHint=reads, destructiveHint=destroys,
                           idempotentHint=idempotent, openWorldHint=open_world)


REGISTERED = {}         # tool name: the function the MCP server calls

ROUTER_LOCKS = {}
# A router that did not answer in time: over NETCONF, and on the SSH command line.
TIMED_OUT = (TimeoutExpiredError, ReadTimeout)
ROUTER_LOCKS_LOCK = threading.Lock()


def tool(function):
    """Register a tool. The function itself talks to a router and waits for it, so the MCP
    server runs it in a thread of its own: over HTTP one slow router does not hold up
    everybody else. Calls for the same router take their turn."""
    @functools.wraps(function)
    def in_turn(*args, **named):
        router = named.get("router_name", args[0] if args else None)
        if not isinstance(router, str) or "router_name" not in parameters:
            return function(*args, **named)
        with ROUTER_LOCKS_LOCK:
            lock = ROUTER_LOCKS.setdefault(router, threading.Lock())
        with lock:
            try:
                return function(*args, **named)
            except TIMED_OUT:
                given = inspect.signature(function).bind(*args, **named).arguments
                return (f"Error on {router}: no answer within "
                        f"{given.get('timeout', core.TIMEOUT)} seconds. The router may still "
                        f"be working on the request: what it did with it is not known.")

    @functools.wraps(function)
    async def in_thread(*args, **named):
        return await anyio.to_thread.run_sync(functools.partial(in_turn, *args, **named))

    parameters = inspect.signature(function).parameters
    REGISTERED[function.__name__] = in_thread
    mcp.tool(annotations=annotations(function.__name__))(in_thread)
    return in_turn


def driver(router):
    """The module that knows how to drive this router's platform."""
    entry, _ = core.device(router)
    return DRIVERS[entry["platform"]]


@tool
def get_router_list() -> str:
    """List the names of the routers this server can reach."""
    core.refresh()
    return ", ".join(sorted(core.DEVICES))


@tool
def get_config(router_name: str, filter_xml: str = "", format: str = "xml",
               compare_rollback: int = -1, timeout: int = core.TIMEOUT) -> str:
    """Show the running configuration as XML. `filter_xml` is a NETCONF subtree filter that
    limits it, for example
    on Junos: <configuration><interfaces/></configuration>
    on IOS XE: <native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native"><interface/></native>
    on IOS XR: <interfaces xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-interface-cfg"/>
    on EOS: <interfaces xmlns="http://openconfig.net/yang/interfaces"/>
    Without one, the whole configuration is returned; on IOS XR that shows every setting
    twice, and the Cisco-IOS-XR-um-* elements are the ones to use. Read the part you mean to
    change first: the change has to use the same element names.

    On Junos only: format="set" gives it as set commands and format="text" in braces;
    compare_rollback=N gives what differs from rollback N (1 is the configuration before
    the last commit), as the router's text diff of the whole configuration. Confirming a
    confirmed commit is itself a commit that changes nothing: right after a confirm,
    rollback 1 shows no difference and rollback 2 is the configuration before the change.

    timeout: how many seconds the router is given to answer (60; up to 600)."""
    entry, platform = core.device(router_name)
    try:
        core.seconds(timeout)
    except ValueError as error:
        return f"Error: {error}."
    if format not in ("xml", "set", "text"):
        return f"Error: format is xml, set or text, not {format!r}."
    if entry["platform"] == "junos" and (format != "xml" or compare_rollback >= 0):
        return junos.config(router_name, filter_xml, format, compare_rollback, timeout)
    if format != "xml" or compare_rollback >= 0:
        return (f"Error on {router_name}: format and compare_rollback are for Junos. This "
                f"platform gives its configuration as XML.")
    subtree = ("subtree", etree.tostring(core.parse(filter_xml, "filter_xml")).decode()) \
        if filter_xml.strip() else core.model_filter(platform)
    with core.netconf(router_name, timeout) as session:
        reply = session.get_config(source="running", filter=subtree).data_ele
    if not filter_xml.strip():
        for top in list(reply):                 # only the model a change can be written in
            if not platform["tops"].match(top.tag):
                reply.remove(top)
    return etree.tostring(reply, pretty_print=True).decode()


@tool
def execute_command(router_name: str, command: str, include: str = "", exclude: str = "",
                    head: int = 0, tail: int = 0, count: bool = False,
                    format: str = "text", timeout: int = core.TIMEOUT) -> str:
    """Run one exec command on a router's command line and return its output, for example
    'show interfaces description', or for BGP 'show ip bgp summary' on IOS XE and EOS and
    'show bgp summary' on IOS XR and Junos.

    Pipes (`|`) are not accepted on any platform: the server filters the output itself, the
    same way everywhere.
    include / exclude: keep the lines that match / do not match a regular expression
        (case ignored), as `| match` or `| include` and `| except` or `| exclude` would.
    head / tail: only the first / last that many lines of what is left.
    count=true: only how many lines are left.
    format: on Junos "xml" or "json" gives the command's structured output; "text" is what
        the command line prints. The Cisco platforms and EOS give text only.
    timeout: how many seconds the router is given to answer (60; up to 600). Raise it for
        a command that is slow on a large table.
    For the configuration use get_config, not a show command. For the same command on
    several routers use execute_command_batch."""
    entry, _ = core.device(router_name)
    if filters.piped(command):
        return f"Error: {filters.REFUSAL}"
    if READ_ONLY and command.split()[:1] != ["show"]:
        return "Error: this server is read-only: only show commands are run."
    if format not in ("text", "xml", "json"):
        return f"Error: format is text, xml or json, not {format!r}."
    if format != "text" and entry["platform"] != "junos":
        return f"Error on {router_name}: this platform gives command output as text only."
    try:
        filters.shape("", include, exclude, head, tail, count)     # refuse before running
        core.seconds(timeout)
    except ValueError as error:
        return f"Error: {error}."
    out = driver(router_name).command(router_name, command, format, timeout)
    if out.startswith(f"Error on {router_name}: "):
        return out
    return filters.shape(out, include, exclude, head, tail, count)


@tool
def execute_command_batch(router_names: list[str], command: str, include: str = "",
                          exclude: str = "", head: int = 0, tail: int = 0,
                          count: bool = False, format: str = "text",
                          timeout: int = core.TIMEOUT) -> str:
    """Run one exec command on several routers at the same time and return each router's
    output under a line `=== name ===`. Every argument but `router_names` is as for
    execute_command and applies to each router. A router that fails gives its error under
    its name and does not stop the others. Name routers of one platform: the same command
    is rarely right on two."""
    names = list(dict.fromkeys(router_names))
    if not names:
        return "Error: router_names is empty."

    def run(name):
        try:
            return execute_command(name, command, include, exclude, head, tail, count,
                                   format, timeout)
        except Exception as error:  # noqa: BLE001  one router's failure is its own result
            return f"Error on {name}: {error}"

    with ThreadPoolExecutor(max_workers=min(len(names), BATCH)) as pool:
        outputs = list(pool.map(run, names))
    return "\n\n".join(f"=== {name} ===\n{out}" for name, out in zip(names, outputs,
                                                                     strict=True))


@tool
def get_facts(router_name: str) -> str:
    """What a router is, as JSON: hostname, model, software version, serial number, and its
    uptime or the time it booted. The same fields on every platform; one that could not be
    read is empty."""
    entry, _ = core.device(router_name)
    return json.dumps({"router": router_name, "platform": entry["platform"],
                       **driver(router_name).facts(router_name)}, indent=1)


@tool
def get_state(router_name: str, filter_xml: str, timeout: int = core.TIMEOUT) -> str:
    """Operational state as XML, over NETCONF, on IOS XE, IOS XR and EOS. `filter_xml` is a
    subtree filter in one of the router's operational models and is required, for example
    on IOS XE: <interfaces-state xmlns="urn:ietf:params:xml:ns:yang:ietf-interfaces"/>
    on IOS XR and EOS: <interfaces xmlns="http://openconfig.net/yang/interfaces"/>
    On Junos use execute_command with format="xml": every show command has structured
    output there.
    timeout: how many seconds the router is given to answer (60; up to 600)."""
    entry, _ = core.device(router_name)
    if entry["platform"] == "junos":
        return (f"Error on {router_name}: on Junos use execute_command with format=\"xml\" "
                f"or \"json\".")
    if not filter_xml.strip():
        return "Error: filter_xml is required, the whole state of a router is very large."
    try:
        return cisco.state(router_name, filter_xml, core.seconds(timeout))
    except ValueError as error:
        return f"Error: {error}."


@tool
def load_and_commit_config(router_name: str, config_text: str, dry_run: bool = False,
                           confirm_timeout_secs: int = 0, comment: str = "") -> str:
    """Change a router's configuration.

    config_text is XML in the router's own YANG model, as get_config returns it, with or
    without a <config> element around it. On IOS XE:
        <native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">
          <interface><GigabitEthernet><name>2</name>
            <description>to xe2</description>
          </GigabitEthernet></interface>
        </native>
    On IOS XR, in the Cisco-IOS-XR-um-* models:
        <interfaces xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-interface-cfg">
          <interface><interface-name>GigabitEthernet0/0/0/0</interface-name>
            <description>to xr2</description>
          </interface>
        </interfaces>
    On EOS, in the OpenConfig models:
        <interfaces xmlns="http://openconfig.net/yang/interfaces">
          <interface><name>Ethernet1</name>
            <config><description>to eos2</description></config>
          </interface>
        </interfaces>
    On Junos, <configuration> as get_config returns it, or lines of set commands:
        set interfaces ge-0/0/0 description "to vsrx1"
        delete protocols bgp group ebgp neighbor 10.0.1.1 shutdown
    or the configuration in braces, as get_config gives it with format="text", which is
    merged into what is there (it adds and changes, it does not remove).
    To remove something in XML, put nc:operation="remove" on its element
    (xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0").
    get_config shows only what is configured. A setting that is not there yet usually has
    the name of its command: a BGP neighbour is shut down with <shutdown/> inside its
    <neighbor> element on both Cisco platforms. The dry run tells you if a name is wrong.

    dry_run=true loads the change into the candidate configuration, has the router validate
    it, returns what would differ from the running configuration, and discards it.
    confirm_timeout_secs > 0 makes it a confirmed commit: the router restores the previous
    configuration by itself after that many seconds unless confirm_commit is called first.
    Junos counts the timer in minutes, so the seconds are rounded up to whole minutes.
    On EOS the timer is 10 seconds at least, the dry run finds only what the model refuses,
    and a commit lists under "Not applied" what the switch answered ok to and left out.
    comment goes into the router's commit log, where the platform has one (Junos)."""
    return driver(router_name).change(router_name, config_text, dry_run,
                                      confirm_timeout_secs, comment)


@tool
def confirm_commit(router_name: str, comment: str = "") -> str:
    """Make a pending confirmed commit permanent, stopping its rollback timer, and save it.
    comment goes into the router's commit log, where the platform has one (Junos)."""
    return driver(router_name).confirm(router_name, comment)


@tool
def rollback_commit(router_name: str, comment: str = "") -> str:
    """Take a pending confirmed commit back now, without waiting for its rollback timer:
    the configuration the router held before that commit is put back. It is an error when
    no confirmed commit is pending, for example after its timer ran out or after it was
    confirmed; it never undoes a change that is permanent.
    On IOS XE the router is told to cancel the commit; on IOS XR to roll back to it, by
    its commit id; on Junos its rollback 1 is committed; on EOS the copy that the timer's
    job would have put back is loaded.
    comment goes into the router's commit log, where the platform has one (Junos, IOS XR)."""
    return driver(router_name).take_back(router_name, comment)


class Bearer:
    """Lets an HTTP request through to the MCP application only with the server's token."""

    def __init__(self, app, token):
        self.app, self.wanted = app, b"Bearer " + token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.wanted):
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body",
                            "body": b"A bearer token is needed.\n"})
                return
        await self.app(scope, receive, send)


def http_app(host, port):
    """The MCP application for HTTP, behind the token in the environment."""
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < TOKEN_MIN:
        raise SystemExit(f"--transport http needs a token of at least {TOKEN_MIN} characters "
                         f"in the environment variable {TOKEN_ENV}: whoever can reach the "
                         f"port can change the routers. `openssl rand -hex 32` makes one.")
    mcp.settings.host, mcp.settings.port = host, port
    if host not in ("127.0.0.1", "localhost", "::1"):
        # The SDK accepts requests for a local name only. That guards a server without a
        # login against web pages in a local browser; here every request needs the token.
        from mcp.server.transport_security import TransportSecuritySettings
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False)
        print(f"Listening on {host}: the token and the routers' configuration cross the "
              f"network unencrypted unless a TLS proxy is in front.", file=sys.stderr)
    return Bearer(mcp.streamable_http_app(), token)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-f", "--devices", required=True, help="JSON file listing the routers")
    parser.add_argument("--watch", nargs=2, metavar=("ROUTER", "TOKEN"),
                        help="run as the rollback watchdog of one timed commit (the server "
                             "starts this itself)")
    parser.add_argument("--models", nargs="*", metavar="ROUTER",
                        help="read the YANG modules of the routers' configuration model "
                             "from them and keep the keys of its lists: every router in "
                             "the file, or the ones named")
    parser.add_argument("--read-only", action="store_true",
                        help="offer no tool that changes a router, and run show commands "
                             "only")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio",
                        help="how clients reach the server: its standard input and output "
                             f"(the default), or HTTP with the token in ${TOKEN_ENV}")
    parser.add_argument("--host", default="127.0.0.1",
                        help="with --transport http, the address to listen on (127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000,
                        help="with --transport http, the port to listen on (8000)")
    options = parser.parse_args()
    core.DEVICES_FILE = os.path.abspath(options.devices)
    core.refresh()
    if options.models is not None:
        for router in options.models or sorted(core.DEVICES):
            models.read_models(router)
    elif options.watch:
        rollback.watch(*options.watch)
    else:
        if options.read_only:
            global READ_ONLY
            READ_ONLY = True
            for tool in CHANGING:
                mcp.remove_tool(tool)
            # What is left only reads, and the command tools run show commands only.
            for name, function in REGISTERED.items():
                if name not in CHANGING:
                    mcp.remove_tool(name)
                    mcp.add_tool(function, annotations=annotations(name, read_only=True))
        if options.transport == "http":
            import uvicorn
            uvicorn.run(http_app(options.host, options.port), host=options.host,
                        port=options.port, log_level="warning")
        else:
            mcp.run()


if __name__ == "__main__":
    main()
