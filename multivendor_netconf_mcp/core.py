"""What every part of the server shares: the device list, the platforms, a NETCONF session."""
import logging
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from lxml import etree
from ncclient import manager, xml_
from ncclient.operations import RaiseMode, RPCError

# ncclient logs every message it sends and receives, configuration included.
logging.getLogger("ncclient").setLevel(logging.WARNING)
DEVICES = {}
DEVICES_FILE = ""
BASE = "urn:ietf:params:xml:ns:netconf:base:1.0"
# The confirming commit comes from a later session and has to name the pending one.
PERSIST = "multivendor-netconf-mcp"

# Per platform:
#   tops    which top-level elements a change may have. The routers show one configuration
#           through several models; a change has to be written in the model the dry run
#           compares, or it would not show there.
#   filter  a subtree filter that fetches that model, where one element holds all of it.
#   models  which of the router's YANG modules hold that model (--models reads these and
#           what they import).
#   named   whether a change line starts with the top-level element's name.
#   save    the call that saves the running configuration, where a commit does not.
#   own_rollback   the router's timer does not undo every change, so the server's watchdog
#           checks when it has run out and restores what the change touched.
#   confirm_needs_check   IOS XR answers "ok" to a confirm when nothing is pending, for
#           example after the timer has already undone the change. It refuses to validate
#           while a confirmed commit is pending, which tells the two apart.
PLATFORMS = {
    "iosxe": {
        "ncclient": "iosxe", "netmiko": "cisco_xe",
        "tops": re.compile(r"^\{http://cisco\.com/ns/yang/Cisco-IOS-XE-native\}native$"),
        "tops_hint": '<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">',
        "filter": "<native xmlns='http://cisco.com/ns/yang/Cisco-IOS-XE-native'/>",
        "models": re.compile(r"^Cisco-IOS-XE-(?!.*(?:oper|rpc|events|deviation))"),
        "named": False,
        "save": '<save-config xmlns="http://cisco.com/yang/cisco-ia"/>',
        "own_rollback": True,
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
PARSER = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                         remove_comments=True, remove_pis=True, remove_blank_text=True)


def state():
    """The folder for what the server keeps: the list keys of the routers' models, and the
    records of its rollback watchdog."""
    return Path(os.environ.get("NETCONF_MCP_STATE",
                               "~/.local/state/multivendor-netconf-mcp")).expanduser()


def device(router):
    if router not in DEVICES:
        raise ValueError(f"Router {router} is not in the device list.")
    entry = DEVICES[router]
    if entry.get("platform") not in PLATFORMS:
        raise ValueError(f"Router {router} needs a platform: {', '.join(PLATFORMS)}.")
    return entry, PLATFORMS[entry["platform"]]


@contextmanager
def netconf(router):
    entry, platform = device(router)
    for attempt in range(ATTEMPTS):
        try:
            session = manager.connect(
                host=entry["host"], port=entry.get("port", 830), username=entry["username"],
                password=entry.get("password"), hostkey_verify=False, timeout=60,
                # With a password, that login only; without one, the user's SSH keys.
                allow_agent="password" not in entry, look_for_keys="password" not in entry,
                device_params={"name": platform["ncclient"]})
            if platform.get("junos"):           # Junos sends warnings as rpc-errors
                session.raise_mode = RaiseMode.ERRORS
            break
        except Exception as error:  # noqa: BLE001  ncclient raises several unrelated types
            if attempt == ATTEMPTS - 1:
                raise RuntimeError(f"Connection error to {router}: {error}") from error
            time.sleep(PAUSE)
    try:
        yield session
    finally:
        session.close_session()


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
