"""What every part of the server shares: the device list, the platforms, a NETCONF session."""
import copy
import getpass
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import paramiko
from lxml import etree
from ncclient import manager, transport, xml_
from ncclient.operations import RaiseMode, RPCError
from ncclient.transport.errors import AuthenticationError, TransportError

# ncclient logs every message it sends and receives, configuration included.
logging.getLogger("ncclient").setLevel(logging.WARNING)
DEVICES = {}
DEVICES_FILE = ""
DEVICES_READ = None    # the file's modification time when it was last read
DEVICES_LOCK = threading.Lock()
# How long a router is given to answer one request, unless the call says otherwise.
TIMEOUT, TIMEOUT_MAX = 60, 600
BASE = "urn:ietf:params:xml:ns:netconf:base:1.0"
# The confirming commit comes from a later session and has to name the pending one.
PERSIST = "multivendor-netconf-mcp"

# On EOS: where the configuration is copied to before a timed commit, and the name of the
# scheduler job that puts it back.
EOS_COPY, EOS_JOB = "flash:netconf-mcp-rollback.cfg", "netconf-mcp-rollback"
EOS_RPC = "http://arista.com/yang/rpc/netconf"

# Per platform:
#   tops    which top-level elements a change may have. The routers show one configuration
#           through several models; a change has to be written in the model the dry run
#           compares, or it would not show there.
#   filter  a subtree filter that fetches that model, where one element holds all of it.
#   models  which of the router's YANG modules hold that model (--models reads these and
#           what they import).
#   named   whether a change line starts with the top-level element's name.
#   save    the call that saves the running configuration, where a commit does not.
#   confirm_needs_check   IOS XR answers "ok" to a confirm when nothing is pending, for
#           example after the timer has already undone the change. It refuses to validate
#           while a confirmed commit is pending, which tells the two apart.
#   rollback_to_commit   IOS XR answers "ok" to a cancel-commit and leaves the commit
#           pending, so a commit is taken back with the router's own rollback call.
PLATFORMS = {
    # Arista EOS shows its configuration through the OpenConfig models. Its NETCONF has no
    # confirmed commit (it answers "ok" to one and commits for good), so the timer is a job
    # in the switch's scheduler that puts back a copy of the configuration: see eos.py.
    "eos": {
        "ncclient": "default", "netmiko": "arista_eos",
        "tops": re.compile(r"^\{http://openconfig\.net/yang/[^}]+\}"),
        "tops_hint": "an element of an OpenConfig model",
        "filter": None,
        "models": re.compile(r"^(openconfig|arista)-"),
        "named": True,
        "save": ('<copy-config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><target>'
                 "<startup/></target><source><running/></source></copy-config>"),
        # What the watchdog loads if the switch's own job did not put the copy back.
        "restore_commands": ("rollback clean-config", f"copy {EOS_COPY} session-config"),
        # OpenConfig keeps an entry's settings in <config>, whose first leaf repeats the key.
        "plain": re.compile(r"^(config|state)$"),
    },
    "iosxe": {
        "ncclient": "iosxe", "netmiko": "cisco_xe",
        "tops": re.compile(r"^\{http://cisco\.com/ns/yang/Cisco-IOS-XE-native\}native$"),
        "tops_hint": '<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">',
        "filter": "<native xmlns='http://cisco.com/ns/yang/Cisco-IOS-XE-native'/>",
        "models": re.compile(r"^Cisco-IOS-XE-(?!.*(?:oper|rpc|events|deviation))"),
        "named": False,
        "save": '<save-config xmlns="http://cisco.com/yang/cisco-ia"/>',
    },
    "iosxr": {
        "ncclient": "iosxr", "netmiko": "cisco_xr",
        "tops": re.compile(r"^\{http://cisco\.com/ns/yang/Cisco-IOS-XR-um-[^}]+\}"),
        "tops_hint": "an element of a Cisco-IOS-XR-um-* model",
        "filter": None,
        "models": re.compile(r"^Cisco-IOS-XR-um-"),
        "named": True,
        "save": None,
        "confirm_needs_check": True,
        "rollback_to_commit": True,
    },
    "junos": {
        "ncclient": "default", "netmiko": "juniper_junos",
        "tops": re.compile(r"^\{http://xml\.juniper\.net/xnm/1\.1/xnm\}configuration$"),
        "tops_hint": "<configuration>",
        "filter": "<configuration xmlns='http://xml.juniper.net/xnm/1.1/xnm'/>",
        "models": re.compile(r"^junos-.*conf-"),
        "named": False,
        "save": None,
        "key_leaf": re.compile(r"^name$"),      # host-name and the like are not keys
        # The modules have a namespace each and the router's XML one for everything, so
        # the model's paths are kept by element name alone.
        "local_paths": True,
        "junos": True,
    },
}
XNM = "http://xml.juniper.net/xnm/1.1/xnm"
# A list entry is named by its key, which NETCONF puts first. Entries of a list with one
# entry are recognised by the name of that first leaf.
KEY_LEAF = re.compile(r"(^|-)(name|number|index|first)$|^id$|-address$")
# IOS XR resets an SSH connection that follows another within about a second, unless
# `ssh server rate-limit` is raised; this server opens one per call.
ATTEMPTS, PAUSE = 4, 1.5
RESET_WITHIN = 5        # seconds: a reset comes at once
# Where a router's host key is looked up, unless its entry names another file.
KNOWN_HOSTS = "~/.ssh/known_hosts"
PARSER = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                         remove_comments=True, remove_pis=True, remove_blank_text=True)


def state():
    """The folder for what the server keeps: the list keys of the routers' models, and the
    records of its rollback watchdog."""
    return Path(os.environ.get("NETCONF_MCP_STATE",
                               "~/.local/state/multivendor-netconf-mcp")).expanduser()


def read_devices(path):
    """The device list in a file: {name: {"host": ..., "platform": ..., ...}}."""
    with open(path, encoding="utf-8") as stream:
        devices = json.load(stream)
    if not isinstance(devices, dict) or not all(isinstance(entry, dict)
                                                for entry in devices.values()):
        raise ValueError("the device list has to be a JSON object of one object per router")
    return devices


def refresh():
    """Read the device list again if its file has changed since it was read, so that a
    router can be added or changed without restarting the server. A file that cannot be
    read or is not a device list leaves the list as it was."""
    if not DEVICES_FILE:
        return
    global DEVICES_READ
    with DEVICES_LOCK:
        changed = None
        try:
            changed = os.stat(DEVICES_FILE).st_mtime_ns
            if changed == DEVICES_READ:
                return
            devices = read_devices(DEVICES_FILE)
        except (OSError, ValueError) as error:
            if DEVICES_READ is None:            # at start there is no list to keep
                raise
            print(f"{DEVICES_FILE} was not read again, the device list stays as it was: "
                  f"{error}", file=sys.stderr)
            DEVICES_READ = changed or DEVICES_READ      # said once per change of the file
            return
        DEVICES.clear()
        DEVICES.update(devices)
        DEVICES_READ = changed


def seconds(timeout):
    """A call's timeout, checked."""
    if not 1 <= timeout <= TIMEOUT_MAX:
        raise ValueError(f"timeout is 1 to {TIMEOUT_MAX} seconds, not {timeout}")
    return timeout


def device(router):
    refresh()
    if router not in DEVICES:
        raise ValueError(f"Router {router} is not in the device list.")
    entry = DEVICES[router]
    if entry.get("platform") not in PLATFORMS:
        raise ValueError(f"Router {router} needs a platform: {', '.join(PLATFORMS)}.")
    return entry, PLATFORMS[entry["platform"]]


def own_name(host, ssh_config):
    """The user to log in as where the device list names none, as ssh has it: the OpenSSH
    configuration's `User` for the host, else the name of the user running this."""
    said = paramiko.SSHConfig.from_path(ssh_config).lookup(host) if ssh_config else {}
    return said.get("user") or getpass.getuser()


def login(router):
    """How to log in to a router, from its entry in the device list: {"password": ...} or
    {"key_file": ...}, or neither for the SSH agent and the user's own keys; "username",
    which is the user's own where the entry has none; "ssh_config"
    where the entry names an OpenSSH configuration file; and "known_hosts", the file a
    host key is looked up in (None: host keys are not checked)."""
    entry, _ = device(router)
    found = {"password": entry.get("password"), "key_file": None, "ssh_config": None}
    if entry.get("password_env"):
        if "password" in entry:
            raise ValueError(f"Router {router} has both password and password_env.")
        found["password"] = os.environ.get(entry["password_env"])
        if not found["password"]:
            raise ValueError(f"Router {router}: the environment variable "
                             f"{entry['password_env']} (password_env) is not set.")
    for field in ("key_file", "ssh_config"):
        if entry.get(field):
            found[field] = str(Path(entry[field]).expanduser())
            if not Path(found[field]).is_file():
                raise ValueError(f"Router {router}: {field} {found[field]} is not a file.")
    if found["password"] and not entry.get("username"):
        raise ValueError(f"Router {router} has a password and no username.")
    found["username"] = entry.get("username") or own_name(entry["host"], found["ssh_config"])
    if entry.get("host_key_check", True) is False:
        found["known_hosts"] = None
    else:
        found["known_hosts"] = str(Path(entry.get("known_hosts") or KNOWN_HOSTS).expanduser())
    return found


def host_keys(known_hosts, host, port):
    """The keys the known_hosts file holds for a host: {key type: key}."""
    try:
        keys = paramiko.HostKeys(known_hosts)
    except OSError:
        return {}
    found = {}
    for name in (f"[{host}]:{port}", host):
        for kind, key in (keys.lookup(name) or {}).items():
            found.setdefault(kind, key)
    return found


UNKNOWN_HOST = ("the host key of {host} is not in {file}. Add it there after checking it "
                "(`ssh-keyscan -p {port} {host}` prints it), or name another file "
                'with "known_hosts" in the device list. In a lab, "host_key_check": false '
                "turns the check off.")
OTHER_KEY = ("{host} showed another host key than the one in {file}. Somebody may be in the "
             "path, or the router's key was replaced: find out which before going on.")
OTHER_TYPE = ("{host} showed a host key of type {shown}, and {file} holds only {held} for "
              "it. Add that key after checking it (`ssh-keyscan -p {port} {host}` prints "
              "every type).")


class HostKeyRefused(Exception):
    """The router's host key is not the one expected. Trying again does not change it."""


def connect(entry, platform, how, port, known, timeout=TIMEOUT):
    """A NETCONF session. ncclient's own connect is not used: for the Cisco platforms it
    accepts any host key, whatever it is told. Here the router's key is compared with
    `known`, the keys of the known_hosts file, before the login is sent; None for no check."""
    handler = manager.make_device_handler({"name": platform["ncclient"]})
    session = transport.SSHSession(handler)
    # The keys come from the one file, not from the user's default known_hosts as well.
    session.load_known_hosts = lambda filename=None: None

    def check(host, fingerprint):
        shown = session._transport.get_remote_server_key()
        mine = known.get(shown.get_name())
        if mine is not None and mine.asbytes() == shown.asbytes():
            return True
        text = OTHER_KEY if mine is not None else OTHER_TYPE
        raise HostKeyRefused(text.format(
            host=host, port=port, file=how["known_hosts"], shown=shown.get_name(),
            held=", ".join(sorted(known))))

    keys = not how["password"]
    try:
        session.connect(
            host=entry["host"], port=port, username=how["username"],
            password=how["password"], timeout=60,
            hostkey_verify=known is not None, unknown_host_cb=check,
            # With a password, that login only; without one, SSH keys.
            allow_agent=keys and not how["key_file"],
            look_for_keys=keys and not how["key_file"],
            key_filename=how["key_file"] if keys else None,
            ssh_config=how["ssh_config"])
    except BaseException:
        if session.transport:
            session.close()
        raise
    return manager.Manager(session, handler, timeout=timeout)


@contextmanager
def netconf(router, timeout=TIMEOUT):
    entry, platform = device(router)
    how = login(router)
    port = entry.get("port", 830)
    known = None
    if how["known_hosts"] is not None:
        known = host_keys(how["known_hosts"], entry["host"], port)
        if not known:
            raise RuntimeError(f"Connection error to {router}: " + UNKNOWN_HOST.format(
                host=entry["host"], port=port, file=how["known_hosts"]))
    for attempt in range(ATTEMPTS):
        started = time.monotonic()
        try:
            session = connect(entry, platform, how, port, known, timeout)
            if platform.get("junos"):           # Junos sends warnings as rpc-errors
                session.raise_mode = RaiseMode.ERRORS
            break
        except HostKeyRefused as error:
            raise RuntimeError(f"Connection error to {router}: {error}") from error
        except Exception as error:  # noqa: BLE001  ncclient raises several unrelated types
            # A connection the router resets is refused at once and worth another try. A
            # login it does not take, or a router that does not answer, is not.
            again = (not isinstance(error, AuthenticationError)
                     and time.monotonic() - started < RESET_WITHIN)
            if not again or attempt == ATTEMPTS - 1:
                raise RuntimeError(f"Connection error to {router}: {error}") from error
            time.sleep(PAUSE)
    try:
        yield session
    finally:
        try:
            session.close_session()
        except TransportError:                  # EOS closes a session whose edit it refused
            pass


def parse(text, what):
    try:
        root = etree.fromstring(text.strip().encode(), PARSER)
    except etree.XMLSyntaxError as error:
        raise ValueError(f"{what} is not well-formed XML: {error}") from error
    if root.getroottree().docinfo.doctype:
        raise ValueError(f"{what} may not carry a DOCTYPE.")
    return root


def config_element(config_text, platform):
    """config_text as a NETCONF <config>: its top-level elements must be the platform's."""
    root = parse(config_text, "config_text")
    tops = list(root) if etree.QName(root).localname == "config" else [root]
    if not tops:
        raise ValueError("config_text is empty.")
    for top in tops:
        if not platform["tops"].match(top.tag):
            raise ValueError("Every top-level element of config_text must be "
                             f"{platform['tops_hint']}; this one is {top.tag}.")
    config = etree.Element(f"{{{BASE}}}config", nsmap={"nc": BASE})
    config.extend(tops)
    return config


def name(element):
    return etree.QName(element).localname


def read(session, source, platform):
    """The platform's model in one of the router's configurations, as XML text."""
    return session.get_config(source, model_filter(platform)).data_xml


def edit(session, config, commands=()):
    """Load a change into the candidate. `commands` are lines for the switch's command
    line that EOS applies in the same commit (its own addition to <edit-config>). The
    server writes them; nothing a caller sends ends up there."""
    if not commands:
        return session.edit_config(target="candidate", config=config)
    rpc = etree.Element(f"{{{BASE}}}edit-config")
    etree.SubElement(etree.SubElement(rpc, f"{{{BASE}}}target"), f"{{{BASE}}}candidate")
    rpc.append(copy.deepcopy(config) if config is not None else etree.Element(f"{{{BASE}}}config"))
    lines = etree.SubElement(rpc, f"{{{EOS_RPC}}}commands")
    for line in commands:
        etree.SubElement(lines, f"{{{EOS_RPC}}}command").text = line
    return session.dispatch(rpc)


def model_filter(platform):
    """What to fetch for a comparison: the platform's model if one element holds it, else
    everything."""
    return ("subtree", platform["filter"]) if platform["filter"] else None


def save(session, platform):
    if platform.get("save"):
        session.dispatch(xml_.to_ele(platform["save"]))


def complaint(error):
    if isinstance(error, RPCError):
        # Junos leaves some of these out; ncclient then has no such attribute at all.
        parts = [getattr(error, name, None) for name in ("tag", "message", "path")]
        return " / ".join(" ".join(str(part).split()) for part in parts if part) or str(error)
    return str(error)
