"""An MCP server for routers that are configured over NETCONF.

    multivendor-netconf-mcp -f devices.json

Its dry run is checked by the router and reported as the paths that change, and its commit
is one the router undoes by itself unless it is confirmed. It applies no rules of its own:
it commits whatever it is given.

devices.json:  {"xe1": {"host": "192.0.2.21", "platform": "iosxe",
                        "username": "netconf", "password": "..."}}
"platform" is "iosxe", "iosxr" or "junos". Optional per router: "port" (830) and "ssh_port"
(22, for show commands). Without a "password" the login is by SSH key, from the agent or
the user's own keys.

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
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from lxml import etree
from mcp.server.fastmcp import FastMCP
from ncclient import manager, xml_
from ncclient.operations import RaiseMode, RPCError
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoBaseException

mcp = FastMCP("netconf")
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


def _state():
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


def _name(element):
    return etree.QName(element).localname


def _key(element):
    """The text of an entry's first leaf: its list key, when it is a list entry."""
    if len(element) and not len(element[0]) and (element[0].text or "").strip():
        return element[0].text.strip()
    return None


def _written(text, also=""):
    """Text as one piece of a change line: a backslash, anything that is not printable (a
    line break among them) and the characters of `also` are written as escapes, so that a
    key or a value cannot read as a second line or as more of the path."""
    return "".join(
        "\\" + ch if ch == "\\" or ch in also
        else ch if ch.isprintable()
        else f"\\u{ord(ch):04x}" for ch in text)


def _c14n(element):
    return etree.tostring(element, method="c14n")


def _pairs(before, after):
    """Entries of a list before and after, paired for comparison. Entries are told apart by
    their first leaf. Where several share it (a list with more than one key, such as a
    static route's prefix and mask), entries that are the same on both sides are dropped
    and every other one is reported whole, as removed or as added."""
    if len(before) <= 1 and len(after) <= 1:
        return [(before[0] if before else None, after[0] if after else None)]
    left = [_c14n(element) for element in after]
    gone = []
    for element in before:
        text = _c14n(element)
        if text in left:
            left.remove(text)
        else:
            gone.append(element)
    kept = [_c14n(element) for element in before]
    new = []
    for element in after:
        text = _c14n(element)
        if text in kept:
            kept.remove(text)
        else:
            new.append(element)
    return [(element, None) for element in gone] + [(None, element) for element in new]


def _label(name, entry, keys):
    """How a list entry is written: its name, and its keys in brackets. `keys` names the
    key leaves where the model is known; None means the first leaf is taken for the key."""
    if keys is None:
        values = [_key(entry)]
    else:
        leaves = {_name(child): (child.text or "").strip() for child in entry if not len(child)}
        values = [leaves.get(key) for key in keys]
    if not values or None in values:
        return name, None
    key = ",".join(values)
    return f"{name}[{_written(key, ']')}]", key


def _compare(old, new, path, out, lists=None, where="", key_leaf=KEY_LEAF, local=False):
    """`lists` holds the keys of every list in the model, by the path of its element (see
    read_models), and `where` is the path of the element being compared."""
    tags = []
    for parent in (old, new):
        for child in (parent if parent is not None else ()):
            if child.tag not in tags:
                tags.append(child.tag)
    for tag in tags:
        olds = [c for c in old if c.tag == tag] if old is not None else []
        news = [c for c in new if c.tag == tag] if new is not None else []
        name = _name((olds or news)[0])
        here = f"{where}/{name if local else tag}"
        keys = lists.get(here) if lists is not None else None
        if keys is None and all(not len(c) for c in olds + news):     # a leaf or a leaf-list
            before = [(c.text or "").strip() for c in olds]
            after = [(c.text or "").strip() for c in news]
            for sign, values, others in (("-", before, after), ("+", after, before)):
                for value in values:
                    if value not in others:
                        out.append(" ".join([sign, *path, name])
                                   + (f" = {_written(value)}" if value else ""))
            continue
        # Where the model does not say (it is not known, or does not hold this element): a
        # list when it has several entries, or a first leaf that is named as keys are.
        keyed = (keys is not None or len(olds) > 1 or len(news) > 1
                 or any(len(c) and key_leaf.search(_name(c[0])) for c in olds + news))
        was, now = {}, {}
        for entries, by_label in ((olds, was), (news, now)):
            for entry in entries:
                label = _label(name, entry, keys)[0] if keyed else name
                by_label.setdefault(label, []).append(entry)
        for label in [*was, *(k for k in now if k not in was)]:
            for before, after in _pairs(was.get(label, []), now.get(label, [])):
                for sign, element in (("-", before), ("+", after)):
                    whole = before is None or after is None
                    if element is not None and not len(element) and whole:
                        out.append(" ".join([sign, *path, label]))
                _compare(before, after, [*path, label], out, lists, here, key_leaf, local)


def _flags(root):
    """Junos marks a statement as switched off or protected with an attribute
    (inactive="inactive"). Written here as part of the configuration, so that it shows in
    a comparison: a leaf's value gains the word, anything else an empty element of that name."""
    for element in list(root.iter()):
        for name in [name for name in element.attrib if not name.startswith("{")]:
            if not len(element) and (element.text or "").strip():
                element.text = f"{element.text.strip()} ({name})"
            else:
                etree.SubElement(element, f"{{{etree.QName(element).namespace}}}{name}")


def changes(running_xml, candidate_xml, platform, lists=None):
    """What differs between two <get-config> replies, one line per leaf, removals first
    within each place: `+ interface GigabitEthernet[2] description = to xe2`."""
    out = []
    old, new = (parse(text, "the router's reply") for text in (running_xml, candidate_xml))
    if platform.get("junos"):
        _flags(old)
        _flags(new)
    tags = []
    for reply in (old, new):
        for top in reply:
            if platform["tops"].match(top.tag) and top.tag not in tags:
                tags.append(top.tag)
    for tag in tags:
        path = [etree.QName(tag).localname] if platform["named"] else []
        local = bool(platform.get("local_paths"))
        _compare(old.find(tag), new.find(tag), path, out, lists,
                 f"/{etree.QName(tag).localname if local else tag}",
                 platform.get("key_leaf", KEY_LEAF), local)
    return out


# --- The keys of the model's lists, read from the router ------------------------------------

MONITORING = "urn:ietf:params:xml:ns:yang:ietf-netconf-monitoring"
NEEDS = re.compile(r"^\s*(?:import|include)\s+([\w.-]+)\s*[{;]", re.M)
_LISTS = {}


def _models_file(session, platform_name):
    """Where the list keys are kept for routers that announce these modules. Junos
    announces none in its hello, so there the list of modules it serves is asked for."""
    announced = "\n".join(sorted(c for c in session.server_capabilities if "module=" in c))
    if not announced:
        reply = session.get(("subtree", f'<netconf-state xmlns="{MONITORING}"><schemas/>'
                                        "</netconf-state>")).data_ele
        announced = "\n".join(sorted(
            f"{schema.findtext(f'{{{MONITORING}}}identifier')} "
            f"{schema.findtext(f'{{{MONITORING}}}version')}"
            for schema in reply.iter(f"{{{MONITORING}}}schema")))
    digest = hashlib.sha256(announced.encode()).hexdigest()[:16]
    path = _state()
    return path / "netconf-models" / f"{platform_name}-{digest}.json"


def _lists(session, platform_name):
    """The keys of the model's lists for this router, or None when --models was not run
    for a router with its modules."""
    path = _models_file(session, platform_name)
    if path not in _LISTS:
        try:
            _LISTS[path] = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
    return _LISTS[path]


def list_keys(modules, wanted, local=False):
    """{path of a list: its key leaves} for the configuration in the modules whose name
    `wanted` matches. `modules` is {name: YANG text} and holds what those import too. A
    path is /{namespace}name for every element from the top, as in the router's XML, or
    /name with `local`."""
    from pyang import context, repository

    class Fetched(repository.Repository):
        def get_modules_and_revisions(self, ctx):
            return [(name, None, name) for name in modules]

        def get_module_from_handle(self, handle):
            return handle, "yang", modules[handle]

    ctx = context.Context(Fetched())
    tops = []
    for name in sorted(modules):
        if wanted.search(name) and not re.search(r"^\s*belongs-to\s", modules[name], re.M):
            tops.append(ctx.add_module(name, modules[name]))
    ctx.validate()
    broken = [f"{position}: {tag} {arguments}" for position, tag, arguments in ctx.errors
              if tag in ("SYNTAX_ERROR", "MODULE_NOT_FOUND", "EOF_ERROR")]
    if broken or None in tops:
        raise ValueError("the modules could not be read: " + "; ".join(broken[:5]))
    found = {}

    def walk(node, where):
        for child in getattr(node, "i_children", ()):
            if child.keyword in ("rpc", "notification", "action") or child.i_config is False:
                continue
            if child.keyword in ("choice", "case"):         # not elements of their own
                walk(child, where)
                continue
            namespace = child.i_module.search_one("namespace").arg
            here = f"{where}/{child.arg}" if local else f"{where}/{{{namespace}}}{child.arg}"
            if child.keyword == "list":
                key = child.search_one("key")
                found[here] = key.arg.split() if key else []
            walk(child, here)

    for top in tops:
        walk(top, "")
    return found


def _schema(session, name):
    """One YANG module from the router. Junos answers get-schema with its own element, so
    the reply is read by hand."""
    ask = etree.Element(f"{{{MONITORING}}}get-schema")
    etree.SubElement(ask, f"{{{MONITORING}}}identifier").text = name
    etree.SubElement(ask, f"{{{MONITORING}}}format").text = "yang"
    reply = etree.fromstring(session.dispatch(ask).xml.encode(), PARSER)
    for element in reply.iter():
        if isinstance(element.tag, str) and _name(element) == "data" and element.text:
            return element.text
    raise ValueError(f"no module {name} in the reply")


def read_models(router):
    """--models: fetch the router's modules, work out the list keys and keep them."""
    _, platform = device(router)
    modules, failed = {}, []
    with netconf(router) as session:
        target = _models_file(session, DEVICES[router]["platform"])
        if target.exists():
            print(f"{router}: the list keys for its modules are already in {target}")
            return
        reply = session.get(("subtree", f'<netconf-state xmlns="{MONITORING}"><schemas/>'
                                        "</netconf-state>")).data_ele
        served = {schema.findtext(f"{{{MONITORING}}}identifier")
                  for schema in reply.iter(f"{{{MONITORING}}}schema")}
        todo = sorted(name for name in served if platform["models"].search(name))
        print(f"{router} serves {len(served)} modules; {len(todo)} hold its configuration "
              "model. Fetching them and what they import...", flush=True)
        while todo:
            name = todo.pop()
            if name in modules or name in failed:
                continue
            try:
                modules[name] = _schema(session, name)
            except (RPCError, ValueError):
                failed.append(name)
                continue
            todo.extend(need for need in NEEDS.findall(modules[name])
                        if need not in modules and need not in failed)
    if failed:
        print(f"Not served by the router: {', '.join(failed)}")
    print(f"Fetched {len(modules)} modules. Working out the list keys...", flush=True)
    found = list_keys(modules, platform["models"], bool(platform.get("local_paths")))
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_text(json.dumps(found))
    print(f"{len(found)} lists, {sum(len(keys) > 1 for keys in found.values())} of them "
          f"with more than one key. Kept in {target}")


def _filter(platform):
    """What to fetch for a comparison: the platform's model if one element holds it, else
    everything."""
    return ("subtree", platform["filter"]) if platform["filter"] else None


def _save(session, platform):
    if platform.get("save"):
        session.dispatch(xml_.to_ele(platform["save"]))


# --- The server's own rollback, for platforms whose timer cannot be relied on ---------------

GRACE = 15          # seconds after the router's timer before the watchdog looks
OPERATION = f"{{{BASE}}}operation"


def _records():
    path = _state()
    path = path / "netconf-rollback"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _record(router):
    """What is known about the unconfirmed timed commit on a router, or None."""
    try:
        return json.loads((_records() / f"{router}.json").read_text())
    except (OSError, ValueError):
        return None


def _forget(router, token=None):
    """Drop the record, if it is still the one with this token."""
    known = _record(router)
    if known and (token is None or known.get("token") == token):
        (_records() / f"{router}.json").unlink(missing_ok=True)


def _model(reply_xml, platform):
    """The element that holds the platform's model in a <get-config> reply."""
    for top in parse(reply_xml, "the router's reply"):
        if platform["tops"].match(top.tag):
            return top
    return None


def _same(one, other):
    return [etree.tostring(e, method="c14n") for e in one] == \
           [etree.tostring(e, method="c14n") for e in other]


def restore_config(before_xml, now_xml, touched, platform):
    """A <config> that puts the touched parts of the model back as they were in before_xml,
    or None when they already are. Each part is replaced whole; an entry that was not
    there before is removed."""
    old, new = _model(before_xml, platform), _model(now_xml, platform)
    if old is None or new is None:
        raise ValueError("the router's reply does not hold its configuration model")
    top = etree.Element(old.tag)
    for tag in touched:
        was, now = old.findall(tag), new.findall(tag)
        if _same(was, now):
            continue
        # A list's entries are told apart by their key; anything else is one container.
        keyed = (len(was) > 1 or len(now) > 1
                 or any(len(e) and KEY_LEAF.search(_name(e[0])) for e in was + now))
        keys = {_key(element) for element in was} if keyed else ({None} if was else set())
        for element in now:
            key = _key(element) if keyed else None
            if key not in keys:
                gone = etree.SubElement(top, tag)
                gone.set(OPERATION, "remove")
                if key is not None:
                    gone.append(copy.deepcopy(element[0]))
        for element in was:
            back = copy.deepcopy(element)
            back.set(OPERATION, "replace")
            top.append(back)
    if not len(top):
        return None
    config = etree.Element(f"{{{BASE}}}config", nsmap={"nc": BASE})
    config.append(top)
    return config


def _arm(router, config, before_xml, seconds):
    """Record a timed commit that is about to be made and start its watchdog."""
    token = secrets.token_hex(8)
    touched = list(dict.fromkeys(child.tag for top in config for child in top))
    path = _records() / f"{router}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"router": router, "token": token, "touched": touched,
                                "deadline": time.time() + seconds, "before": before_xml}))
    with open(_records() / "watchdog.log", "a") as log:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "-f", DEVICES_FILE,
                          "--watch", router, token], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True)
    return token


def watch(router, token):
    """The watchdog: wait for the timer, then restore what an unconfirmed change touched."""
    def say(text):
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {router} {token} {text}", flush=True)

    record = _record(router)
    if not record or record.get("token") != token:
        return
    _, platform = device(router)
    time.sleep(max(0, record["deadline"] + GRACE - time.time()))
    for attempt in range(8):
        record = _record(router)
        if not record or record.get("token") != token:
            return say("confirmed, or replaced by a later commit: nothing to do")
        try:
            with netconf(router) as session:
                now_xml = session.get_config("running", _filter(platform)).data_xml
                config = restore_config(record["before"], now_xml, record["touched"], platform)
                if config is None:
                    _forget(router, token)
                    return say("the router restored the configuration by itself"
                               if attempt == 0 else "restored")
                say("the change is still in place after its timer: restoring")
                with session.locked("candidate"):
                    session.discard_changes()
                    session.edit_config(target="candidate", config=config,
                                        error_option="rollback-on-error")
                    session.commit()
                _save(session, platform)
        except Exception as error:  # noqa: BLE001  keep trying: nobody else will undo it
            say(f"attempt {attempt + 1} failed: {_complaint(error)}")
        time.sleep(10)
    say("GAVE UP: the unconfirmed change may still be in place")


def _complaint(error):
    if isinstance(error, RPCError):
        # Junos leaves some of these out; ncclient then has no such attribute at all.
        parts = [getattr(error, name, None) for name in ("tag", "message", "path")]
        return " / ".join(" ".join(str(part).split()) for part in parts if part) or str(error)
    return str(error)


@mcp.tool()
def get_router_list() -> str:
    """List the names of the routers this server can reach."""
    return ", ".join(sorted(DEVICES))


@mcp.tool()
def get_config(router_name: str, filter_xml: str = "") -> str:
    """Show the running configuration as XML. `filter_xml` is a NETCONF subtree filter that
    limits it, for example
    on IOS XE: <native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native"><interface/></native>
    on IOS XR: <interfaces xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-interface-cfg"/>
    Without one, the whole configuration is returned; on IOS XR that shows every setting
    twice, and the Cisco-IOS-XR-um-* elements are the ones to use. Read the part you mean to
    change first: the change has to use the same element names."""
    _, platform = device(router_name)
    subtree = ("subtree", etree.tostring(parse(filter_xml, "filter_xml")).decode()) \
        if filter_xml.strip() else _filter(platform)
    with netconf(router_name) as session:
        reply = session.get_config(source="running", filter=subtree).data_ele
    if not filter_xml.strip():
        for top in list(reply):                 # only the model a change can be written in
            if not platform["tops"].match(top.tag):
                reply.remove(top)
    return etree.tostring(reply, pretty_print=True).decode()


@mcp.tool()
def execute_command(router_name: str, command: str) -> str:
    """Run one exec command on a router's command line and return its output, for example
    'show interfaces description', or for BGP 'show ip bgp summary' on IOS XE and
    'show bgp summary' on IOS XR and Junos.

    On Junos the command goes over NETCONF, where the router honours `| display ...` and
    `| compare ...` and ignores any other pipe (match, except, count, last, ...) without
    saying so: leave those out and filter the output yourself."""
    entry, platform = device(router_name)
    if platform.get("junos"):                   # Junos runs commands over NETCONF too
        ask = etree.Element("command", format="text")
        ask.text = command
        with netconf(router_name) as session:
            try:
                reply = etree.fromstring(session.dispatch(ask).xml.encode(), PARSER)
            except RPCError as error:
                return f"Error on {router_name}: {_complaint(error)}"
        return "".join(reply.itertext()).strip("\n") or "(no output)"
    for attempt in range(ATTEMPTS):
        try:
            ssh = ConnectHandler(device_type=platform["netmiko"], host=entry["host"],
                                 port=entry.get("ssh_port", 22), username=entry["username"],
                                 password=entry.get("password"), conn_timeout=20,
                                 allow_agent="password" not in entry)
            break
        except (NetmikoBaseException, OSError) as error:
            if attempt == ATTEMPTS - 1:
                raise RuntimeError(f"Connection error to {router_name}: {error}") from error
            time.sleep(PAUSE)
    try:
        out = ssh.send_command(command, expect_string=r"[>#]\s*$", read_timeout=60)
        return out or "(no output)"
    finally:
        ssh.disconnect()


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
    _, platform = device(router_name)
    if platform.get("junos"):
        return _junos_change(router_name, config_text, dry_run, confirm_timeout_secs, comment)
    config = config_element(config_text, platform)
    own = platform.get("own_rollback")
    if own and _record(router_name):
        return (f"Error on {router_name}: an unconfirmed change is waiting for its timer or "
                f"is being undone. Confirm it, or try again when it is gone.")
    token = None
    with netconf(router_name) as session:
        try:
            with session.locked("candidate"):
                session.discard_changes()
                try:
                    session.edit_config(target="candidate", config=config,
                                        error_option="rollback-on-error")
                    session.validate(source="candidate")
                    # Worked out under the lock for a commit as well: it is what this
                    # commit changes, which a caller can hold against its dry run.
                    before = session.get_config("running", _filter(platform)).data_xml
                    diff = "\n".join(changes(
                        before, session.get_config("candidate", _filter(platform)).data_xml,
                        platform, _lists(session, DEVICES[router_name]["platform"])))
                    if dry_run:
                        note = ("" if diff else
                                " The configuration already holds this: nothing would change.")
                        return (f"Dry run: validated by {router_name}.{note}\nChanges:\n{diff}")
                    if confirm_timeout_secs > 0:
                        if own:
                            token = _arm(router_name, config, before, confirm_timeout_secs)
                        session.commit(confirmed=True, timeout=str(confirm_timeout_secs),
                                       persist=PERSIST)
                        token = None            # committed: the watchdog has work to do
                        return (f"Configuration committed on {router_name}. The router "
                                f"restores the previous configuration by itself in "
                                f"{confirm_timeout_secs} seconds unless confirm_commit is called."
                                f"\nChanges:\n{diff}")
                    session.commit()
                finally:
                    session.discard_changes()
                    if token:                   # the commit did not happen
                        _forget(router_name, token)
            _save(session, platform)
            return f"Configuration committed on {router_name}.\nChanges:\n{diff}"
        except RPCError as error:
            return f"Error on {router_name}: {_complaint(error)}"


# --- Junos -----------------------------------------------------------------------------------

def _reply(session, rpc):
    """Send one of Junos's own calls; the reply as an element."""
    return etree.fromstring(session.dispatch(etree.fromstring(rpc)).xml.encode(), PARSER)


def _texts(element, name):
    return [(e.text or "").strip() for e in element.iter()
            if isinstance(e.tag, str) and _name(e) == name]


def _junos_pending(session, entry):
    """Whether the latest commit is a confirmed commit still waiting. Junos marks it with
    <commit-confirmed>rollback pending</commit-confirmed>. Releases without that element
    (20.4) are told by the commit's comment, which there does not outlive the confirm; set
    "legacy_pending": true for such a router."""
    reply = _reply(session, "<get-commit-information/>")
    latest = next((e for e in reply.iter()
                   if isinstance(e.tag, str) and _name(e) == "commit-history"), None)
    if latest is None:
        return False
    if "rollback pending" in _texts(latest, "commit-confirmed"):
        return True
    return bool(entry.get("legacy_pending")) and any(
        text.startswith("commit confirmed, rollback in") for text in _texts(latest, "comment"))


def _junos_load(session, config_text, platform):
    """Load a change into the candidate: XML, or lines of set commands."""
    if config_text.lstrip().startswith("<"):
        root = parse(config_text, "config_text")
        for element in root.iter():             # <configuration> is accepted without xmlns
            if isinstance(element.tag, str) and not etree.QName(element).namespace:
                element.tag = f"{{{XNM}}}{element.tag}"
        if _name(root) == "config":
            root.tag = f"{{{BASE}}}config"
        session.edit_config(target="candidate",
                            config=config_element(etree.tostring(root).decode(), platform))
        return
    load = etree.Element("load-configuration", action="set", format="text")
    etree.SubElement(load, "configuration-set").text = config_text
    reply = etree.fromstring(session.dispatch(load).xml.encode(), PARSER)
    errors = [" / ".join(_texts(error, "error-message") + _texts(error, "bad-element"))
              for error in reply.iter()
              if isinstance(error.tag, str) and _name(error) == "rpc-error"
              and "error" in _texts(error, "error-severity")]
    if errors:
        raise ValueError("; ".join(errors))


def _junos_commit(session, minutes=0, comment=""):
    commit = etree.Element("commit-configuration")
    if minutes:
        etree.SubElement(commit, "confirmed")
        etree.SubElement(commit, "confirm-timeout").text = str(minutes)
    if comment:
        etree.SubElement(commit, "log").text = comment
    session.dispatch(commit)


def _junos_change(router, config_text, dry_run, seconds, comment):
    entry, platform = device(router)
    with netconf(router) as session:
        try:
            with session.locked("candidate"):
                # Any commit makes a pending confirmed commit permanent.
                if not dry_run and _junos_pending(session, entry):
                    return (f"Error on {router}: a confirmed commit is waiting to be "
                            f"confirmed or rolled back. Confirm it, or try again when it "
                            f"is gone.")
                lists = _lists(session, entry["platform"])
                before = session.get_config("running", _filter(platform)).data_xml
                # The candidate is shared with everybody who configures the router.
                if changes(before, session.get_config("candidate", _filter(platform)).data_xml,
                           platform, lists):
                    return (f"Error on {router}: the candidate configuration holds "
                            f"uncommitted changes that are not this server's. Nothing was "
                            f"loaded.")
                try:
                    _junos_load(session, config_text, platform)
                    session.validate(source="candidate")
                    diff = "\n".join(changes(
                        before, session.get_config("candidate", _filter(platform)).data_xml,
                        platform, lists))
                    if dry_run:
                        note = ("" if diff else
                                " The configuration already holds this: nothing would change.")
                        return f"Dry run: validated by {router}.{note}\nChanges:\n{diff}"
                    if not diff:                # a commit would start no timer to confirm
                        return (f"Error on {router}: nothing to commit, the configuration "
                                f"already holds this.")
                    minutes = -(-seconds // 60) if seconds > 0 else 0
                    _junos_commit(session, minutes, comment)
                    if minutes:
                        return (f"Configuration committed on {router}. The router restores "
                                f"the previous configuration by itself in {minutes} "
                                f"minutes unless confirm_commit is called.\nChanges:\n{diff}")
                    return f"Configuration committed on {router}.\nChanges:\n{diff}"
                finally:
                    session.discard_changes()   # the candidate was the running one before
        except (RPCError, ValueError) as error:
            return f"Error on {router}: {_complaint(error)}"


def _junos_confirm(router, comment):
    entry, platform = device(router)
    with netconf(router) as session:
        try:
            with session.locked("candidate"):
                if not _junos_pending(session, entry):
                    return (f"Error on {router}: no confirmed commit is pending. If its "
                            f"timer ran out, the router has restored the previous "
                            f"configuration.")
                if changes(session.get_config("running", _filter(platform)).data_xml,
                           session.get_config("candidate", _filter(platform)).data_xml,
                           platform):
                    return (f"Error on {router}: the candidate configuration holds "
                            f"uncommitted changes, which a confirm would commit with it. "
                            f"Nothing was confirmed.")
                _junos_commit(session, comment=comment)
        except RPCError as error:
            return f"Error on {router}: {_complaint(error)}"
    return f"Commit confirmed on {router}."


def _pending(session):
    try:
        session.validate(source="candidate")
    except RPCError as error:
        return error.tag == "in-use"
    return False


@mcp.tool()
def confirm_commit(router_name: str, comment: str = "") -> str:
    """Make a pending confirmed commit permanent, stopping its rollback timer, and save it.
    comment goes into the router's commit log, where the platform has one (Junos)."""
    _, platform = device(router_name)
    if platform.get("junos"):
        return _junos_confirm(router_name, comment)
    record = _record(router_name) if platform.get("own_rollback") else None
    if platform.get("own_rollback") and (not record or time.time() >= record["deadline"]):
        return (f"Error on {router_name}: no confirmed commit is pending. If its timer ran "
                f"out, the previous configuration is restored.")
    with netconf(router_name) as session:
        try:
            if platform.get("confirm_needs_check") and not _pending(session):
                return (f"Error on {router_name}: no confirmed commit is pending. If its "
                        f"timer ran out, the router has restored the previous configuration.")
            session.commit(persist_id=PERSIST)
            if record:
                _forget(router_name, record["token"])
            _save(session, platform)
        except RPCError as error:
            return f"Error on {router_name}: {_complaint(error)}"
    return f"Commit confirmed on {router_name}."


def main():
    global DEVICES_FILE
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-f", "--devices", required=True, help="JSON file listing the routers")
    parser.add_argument("--watch", nargs=2, metavar=("ROUTER", "TOKEN"),
                        help="run as the rollback watchdog of one timed commit (the server "
                             "starts this itself)")
    parser.add_argument("--models", nargs="*", metavar="ROUTER",
                        help="read the YANG modules of the routers' configuration model "
                             "from them and keep the keys of its lists: every router in "
                             "the file, or the ones named")
    options = parser.parse_args()
    DEVICES_FILE = os.path.abspath(options.devices)
    with open(DEVICES_FILE, encoding="utf-8") as stream:
        DEVICES.update(json.load(stream))
    if options.models is not None:
        for router in options.models or sorted(DEVICES):
            read_models(router)
    elif options.watch:
        watch(*options.watch)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
