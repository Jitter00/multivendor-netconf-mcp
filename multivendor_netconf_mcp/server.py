"""An MCP server for routers that are configured over NETCONF.

    multivendor-netconf-mcp -f devices.json

Its dry run is checked by the router and reported as the paths that change, and its commit
is one the router undoes by itself unless it is confirmed. It applies no rules of its own:
it commits whatever it is given.

devices.json:  {"xe1": {"host": "192.0.2.21", "platform": "iosxe",
                        "username": "netconf", "password": "..."}}
"platform" is "iosxe", "iosxr" or "junos". Optional per router: "port" (830) and "ssh_port"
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
while one is pending, and leaves alone a candidate that holds somebody's uncommitted work.

IOS XE does not undo every unconfirmed change when the timer runs out (17.13 leaves a change
under `router bgp` in place). For that platform the server keeps the configuration it read
before a timed commit, and starts a watchdog of its own (this file run with --watch) that
outlives the server: when the timer has run out and the change was not confirmed, it puts
back the parts of the configuration the change touched, if the router has not.

    multivendor-netconf-mcp -f devices.json --models

reads the YANG modules of each router's configuration model from the router itself and
keeps the keys of every list in it. Routers that announce the same modules share one
table, so each software release is read once; router names after --models limit it to
those. With them the
change list names a list entry by all of its keys. Without them the server takes an entry's
first leaf for its key.
"""
import argparse
import json
import os

from lxml import etree
from mcp.server.fastmcp import FastMCP

from . import cisco, core, filters, junos, models, rollback

mcp = FastMCP("netconf")
DRIVERS = {"junos": junos, "iosxe": cisco, "iosxr": cisco}
READ_ONLY = False       # --read-only: no tool that changes a router, and show commands only
CHANGING = ("load_and_commit_config", "confirm_commit")


def driver(router):
    """The module that knows how to drive this router's platform."""
    entry, _ = core.device(router)
    return DRIVERS[entry["platform"]]


@mcp.tool()
def get_router_list() -> str:
    """List the names of the routers this server can reach."""
    return ", ".join(sorted(core.DEVICES))


@mcp.tool()
def get_config(router_name: str, filter_xml: str = "", format: str = "xml",
               compare_rollback: int = -1) -> str:
    """Show the running configuration as XML. `filter_xml` is a NETCONF subtree filter that
    limits it, for example
    on Junos: <configuration><interfaces/></configuration>
    on IOS XE: <native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native"><interface/></native>
    on IOS XR: <interfaces xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-interface-cfg"/>
    Without one, the whole configuration is returned; on IOS XR that shows every setting
    twice, and the Cisco-IOS-XR-um-* elements are the ones to use. Read the part you mean to
    change first: the change has to use the same element names.

    On Junos only: format="set" gives it as set commands and format="text" in braces;
    compare_rollback=N gives what differs from rollback N (1 is the configuration before
    the last commit), as the router's text diff of the whole configuration. Confirming a
    confirmed commit is itself a commit that changes nothing: right after a confirm,
    rollback 1 shows no difference and rollback 2 is the configuration before the change."""
    entry, platform = core.device(router_name)
    if format not in ("xml", "set", "text"):
        return f"Error: format is xml, set or text, not {format!r}."
    if entry["platform"] == "junos" and (format != "xml" or compare_rollback >= 0):
        return junos.config(router_name, filter_xml, format, compare_rollback)
    if format != "xml" or compare_rollback >= 0:
        return (f"Error on {router_name}: format and compare_rollback are for Junos. This "
                f"platform gives its configuration as XML.")
    subtree = ("subtree", etree.tostring(core.parse(filter_xml, "filter_xml")).decode()) \
        if filter_xml.strip() else core.model_filter(platform)
    with core.netconf(router_name) as session:
        reply = session.get_config(source="running", filter=subtree).data_ele
    if not filter_xml.strip():
        for top in list(reply):                 # only the model a change can be written in
            if not platform["tops"].match(top.tag):
                reply.remove(top)
    return etree.tostring(reply, pretty_print=True).decode()


@mcp.tool()
def execute_command(router_name: str, command: str, include: str = "", exclude: str = "",
                    head: int = 0, tail: int = 0, count: bool = False,
                    format: str = "text") -> str:
    """Run one exec command on a router's command line and return its output, for example
    'show interfaces description', or for BGP 'show ip bgp summary' on IOS XE and
    'show bgp summary' on IOS XR and Junos.

    Pipes (`|`) are not accepted on any platform: the server filters the output itself, the
    same way everywhere.
    include / exclude: keep the lines that match / do not match a regular expression
        (case ignored), as `| match` or `| include` and `| except` or `| exclude` would.
    head / tail: only the first / last that many lines of what is left.
    count=true: only how many lines are left.
    format: on Junos "xml" or "json" gives the command's structured output; "text" is what
        the command line prints. The Cisco platforms give text only.
    For the configuration use get_config, not a show command."""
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
    except ValueError as error:
        return f"Error: {error}."
    out = driver(router_name).command(router_name, command, format)
    if out.startswith(f"Error on {router_name}: "):
        return out
    return filters.shape(out, include, exclude, head, tail, count)


@mcp.tool()
def get_facts(router_name: str) -> str:
    """What a router is, as JSON: hostname, model, software version, serial number, and its
    uptime or the time it booted. The same fields on every platform; one that could not be
    read is empty."""
    entry, _ = core.device(router_name)
    return json.dumps({"router": router_name, "platform": entry["platform"],
                       **driver(router_name).facts(router_name)}, indent=1)


@mcp.tool()
def get_state(router_name: str, filter_xml: str) -> str:
    """Operational state as XML, over NETCONF, on IOS XE and IOS XR. `filter_xml` is a
    subtree filter in one of the router's operational models and is required, for example
    on IOS XE: <interfaces-state xmlns="urn:ietf:params:xml:ns:yang:ietf-interfaces"/>
    on IOS XR: <interfaces xmlns="http://openconfig.net/yang/interfaces"/>
    On Junos use execute_command with format="xml": every show command has structured
    output there."""
    entry, _ = core.device(router_name)
    if entry["platform"] == "junos":
        return (f"Error on {router_name}: on Junos use execute_command with format=\"xml\" "
                f"or \"json\".")
    if not filter_xml.strip():
        return "Error: filter_xml is required, the whole state of a router is very large."
    return cisco.state(router_name, filter_xml)


@mcp.tool()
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
    On Junos, <configuration> as get_config returns it, or lines of set commands:
        set interfaces ge-0/0/0 description "to vsrx1"
        delete protocols bgp group ebgp neighbor 10.0.1.1 shutdown
    or the configuration in braces, as get_config gives it with format="text", which is
    merged into what is there (it adds and changes, it does not remove).
    To remove something in XML, put nc:operation="remove" on its element
    (xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0").
    get_config shows only what is configured. A setting that is not there yet usually has
    the name of its command: a BGP neighbour is shut down with <shutdown/> inside its
    <neighbor> element on both platforms. The dry run tells you if a name is wrong.

    dry_run=true loads the change into the candidate configuration, has the router validate
    it, returns what would differ from the running configuration, and discards it.
    confirm_timeout_secs > 0 makes it a confirmed commit: the router restores the previous
    configuration by itself after that many seconds unless confirm_commit is called first.
    Junos counts the timer in minutes, so the seconds are rounded up to whole minutes.
    comment goes into the router's commit log, where the platform has one (Junos)."""
    return driver(router_name).change(router_name, config_text, dry_run,
                                      confirm_timeout_secs, comment)


@mcp.tool()
def confirm_commit(router_name: str, comment: str = "") -> str:
    """Make a pending confirmed commit permanent, stopping its rollback timer, and save it.
    comment goes into the router's commit log, where the platform has one (Junos)."""
    return driver(router_name).confirm(router_name, comment)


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
    options = parser.parse_args()
    core.DEVICES_FILE = os.path.abspath(options.devices)
    with open(core.DEVICES_FILE, encoding="utf-8") as stream:
        core.DEVICES.update(json.load(stream))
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
        mcp.run()


if __name__ == "__main__":
    main()
