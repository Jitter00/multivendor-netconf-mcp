"""The server's own rollback, for platforms whose timer cannot be relied on: IOS XE, and
Arista EOS, where the timer is a job the server leaves in the switch's scheduler."""
import copy
import json
import re
import secrets
import subprocess
import sys
import time

from lxml import etree

from . import core, diff

GRACE = 15          # seconds after the router's timer before the watchdog looks
OPERATION = f"{{{core.BASE}}}operation"


def records():
    path = core.state()
    path = path / "netconf-rollback"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def record(router):
    """What is known about the unconfirmed timed commit on a router, or None."""
    try:
        return json.loads((records() / f"{router}.json").read_text())
    except (OSError, ValueError):
        return None


def forget(router, token=None):
    """Drop the record, if it is still the one with this token."""
    known = record(router)
    if known and (token is None or known.get("token") == token):
        (records() / f"{router}.json").unlink(missing_ok=True)


def _models(reply_xml, platform):
    """The elements that hold the platform's model in a <get-config> reply, by their tag."""
    return {top.tag: top for top in core.parse(reply_xml, "the router's reply")
            if platform["tops"].match(top.tag)}


def _is_leaf(element):
    return not len(element)


def _text(element):
    return (element.text or "").strip()


def _same(one, other):
    return etree.tostring(one, method="c14n") == etree.tostring(other, method="c14n")


def _keys(element, beside, where, lists):
    """The key leaves of a list entry, or None for what is not an entry. Where the model is
    not known, the first leaf is taken for the key, as the change list does."""
    if _is_leaf(element):
        return None
    if lists is not None and where in lists:
        return [child for name in lists[where] for child in element
                if core.name(child) == name and _is_leaf(child)]
    first = element[0]
    if _is_leaf(first) and _text(first) and (
            len(beside) > 1 or core.KEY_LEAF.search(core.name(first))):
        return [first]
    return None


def _find(parent, element, keys):
    """The counterpart of an element of the change in a configuration, or None."""
    for other in parent.findall(element.tag) if parent is not None else ():
        if all((other.findtext(key.tag) or "").strip() == _text(key) for key in keys or ()):
            return other
    return None


def _marked(element, operation, keys=()):
    out = etree.Element(element.tag)
    out.set(OPERATION, operation)
    if _is_leaf(element):
        out.text = element.text
    out.extend(copy.deepcopy(key) for key in keys)
    return out


def _words(lines):
    """The words of command lines, and the number at the end of an interface's name."""
    found = set()
    for _, line in lines:
        for word in line.split():
            found.add(word)
            found.update(re.findall(r"^[A-Za-z-]+(\d[\d/.]*)$", word))
    return found


def _made_by_change(entry, now, keys, cli):
    """Whether a list entry that the copy does not hold was made by the change, so that it
    can be removed whole. The copy alone does not say: IOS XE leaves configuration out of
    its NETCONF reading that the command line shows. `cli` is the command line's
    configuration before the change and now."""
    ours = {_text(leaf) for leaf in entry.iter() if _is_leaf(leaf)}
    extra = {_text(leaf) for leaf in now.iter() if _is_leaf(leaf)} - ours
    if cli is None:
        return not extra
    before, after = cli
    known = _words(before)
    return (any(_text(key) in _words(cli_lost(after, before)) for key in keys)
            and not any(text in known for text in extra if text))


def _undo(change, was, now, where, lists, cli, skip=()):
    """What takes `change` back below one element: a list of elements to merge."""
    out, seen = [], []
    replaced = change.get(OPERATION) == "replace"
    displaces = False
    for child in change:
        if any(child is key for key in skip):
            continue
        here = f"{where}/{child.tag}"
        beside = max((parent.findall(child.tag) for parent in (change, was, now)
                      if parent is not None), key=len)
        keys = _keys(child, beside, here, lists)
        if keys is None and _is_leaf(child) and len(beside) > 1:     # a leaf-list
            olds = [_text(e) for e in was.findall(child.tag)] if was is not None else []
            news = [_text(e) for e in now.findall(child.tag)] if now is not None else []
            if _text(child) in news and _text(child) not in olds:
                out.append(_marked(child, "remove"))
            elif _text(child) in olds and _text(child) not in news:
                back = etree.Element(child.tag)
                back.text = child.text
                out.append(back)
            continue
        old, new = _find(was, child, keys), _find(now, child, keys)
        seen.extend(element for element in (old,) if element is not None)
        gone = child.get(OPERATION) in ("remove", "delete")
        displaces = displaces or (old is None and keys is None and not gone)
        if new is None or gone:
            if old is not None and (new is None or not _same(old, new)):
                out.append(copy.deepcopy(old))
        elif _is_leaf(child):
            if old is None:
                if _is_leaf(new):           # with children it is a container, not ours alone
                    out.append(_marked(new, "remove"))
            elif _is_leaf(old) and _text(old) != _text(new):
                out.append(copy.deepcopy(old))
        elif old is None and keys and _made_by_change(child, new, keys, cli):
            out.append(_marked(child, "remove", keys))
        else:
            inside = _undo(child, old, new, here, lists, cli, keys or ())
            if inside:
                part = etree.Element(child.tag)
                part.extend(copy.deepcopy(key) for key in keys or ())
                part.extend(inside)
                out.append(part)
    # What the change displaced without naming it: the other case of a choice, beside a
    # new element, or whatever a "replace" left out. Anything else that is gone was
    # removed by somebody else. The top level holds no such choice.
    if where.count("/{") < 2 or not (displaces or replaced):
        return out
    for old in was if was is not None else ():
        if any(old is element for element in seen) or any(old.tag == key.tag for key in skip):
            continue
        beside = was.findall(old.tag)
        keys = _keys(old, beside, f"{where}/{old.tag}", lists)
        if not replaced and (keys is not None or len(beside) > 1):
            continue
        if now is None or not any(_same(old, other) for other in now.findall(old.tag)) \
                and (_find(now, old, keys) is None or _is_leaf(old) and len(beside) > 1):
            out.append(copy.deepcopy(old))
    return out


def undo_config(known, now_xml, platform, lists=None, cli_now=None):
    """A <config> that takes a recorded change back, or None when nothing of it is left.
    Only what the change wrote is removed or set to what it was: the copy from before can
    lack configuration that the router has, and replacing a whole part with it would
    delete that (IOS XE 17.13: `network` and `redistribute` under `router bgp`, while the
    command line shows no address family)."""
    old, new = _models(known["before"], platform), _models(now_xml, platform)
    if not new:
        raise ValueError("the router's reply does not hold its configuration model")
    cli = (known["cli"], cli_now) if known.get("cli") and cli_now else None
    config = etree.Element(f"{{{core.BASE}}}config", nsmap={"nc": core.BASE})
    for top in core.parse(known["change"], "the recorded change"):
        inside = _undo(top, old.get(top.tag), new.get(top.tag), f"/{top.tag}", lists, cli)
        if inside:
            etree.SubElement(config, top.tag).extend(inside)
    return config if len(config) else None


def cli_lines(text):
    """`show running-config` as [section, line] pairs, without indentation: IOS XE moves
    lines of `router bgp` under an address family when one is configured. None when the
    text is not a whole configuration."""
    if not re.search(r"^hostname ", text, re.M) or not re.search(r"^end\s*$", text, re.M):
        return None
    out, section = [], ""
    for line in text.splitlines():
        if not line.strip() or line.startswith(("!", "Building", "Current configuration")):
            continue
        if not line.startswith(" "):
            section = line.strip()
        out.append([section, line.strip()])
    return out


def cli_lost(before, now):
    """The lines of one configuration that another no longer has."""
    left = {tuple(line) for line in now}
    return [line for line in before if tuple(line) not in left]


def lost_text(lost):
    return "; ".join(line if line == section else f"{section} / {line}"
                     for section, line in lost[:10]) + (" ..." if len(lost) > 10 else "")


def check_and_save(session, known, cli_now, platform):
    """Save after a change was taken back, unless the command line shows that something
    from before the change is missing: startup may be the only place that still has it.
    Returns what to tell about it."""
    if not known.get("cli") or not cli_now:
        return ("Not saved to startup: the configuration could not be compared with the "
                "command line's. Check it.")
    lost = cli_lost(known["cli"], cli_now)
    if lost:
        return ("NOT SAVED to startup: the command line no longer shows what was there "
                f"before the change: {lost_text(lost)}")
    core.save(session, platform)
    return ""


def still_there(known, now_xml, platform):
    """The lines of a recorded change that the configuration still holds, where the whole
    configuration is put back and not the parts the change touched. A switch that put it
    back by itself may differ from before in what it derives (an empty container here, a
    default there): that is not the change, and restoring once more does not take it away.
    A record written before changes were kept with it counts every difference."""
    lines = diff.changes(known["before"], now_xml, platform)
    own = known.get("lines")
    return lines if own is None else [line for line in lines if line in own]


def load_back(session, config, platform):
    """Commit what puts a configuration back: `config`, or on a platform that keeps a
    copy of the whole configuration, that copy, which is then saved."""
    with session.locked("candidate"):
        session.discard_changes()
        if platform.get("restore_commands"):    # the whole configuration, as it was saved
            core.edit(session, None, platform["restore_commands"])
        else:
            session.edit_config(target="candidate", config=config,
                                error_option="rollback-on-error")
        session.commit()
    if platform.get("restore_commands"):
        core.save(session, platform)


def arm(router, config, before_xml, seconds, lines=None, cli=None):
    """Record a timed commit that is about to be made and start its watchdog. `lines` is
    the change as diff.changes() lists it without list keys from the models, for a
    platform whose watchdog compares whole configurations. `cli` is the configuration as
    the command line shows it (cli_lines), for one whose watchdog takes back the change."""
    token = secrets.token_hex(8)
    path = records() / f"{router}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"router": router, "token": token,
                                "change": etree.tostring(config).decode(), "cli": cli,
                                "deadline": time.time() + seconds, "before": before_xml,
                                **({} if lines is None else {"lines": lines})}))
    with open(records() / "watchdog.log", "a") as log:
        subprocess.Popen([sys.executable, "-m", "multivendor_netconf_mcp", "-f",
                          core.DEVICES_FILE, "--watch", router, token],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return token


def settle(router, token, after_xml):
    """Keep in the record what the configuration was right after the commit, so that the
    confirm can tell whether anything else was configured during the timer."""
    known = record(router)
    if known and known.get("token") == token:
        known["after"] = after_xml
        (records() / f"{router}.json").write_text(json.dumps(known))


def meanwhile(known, now_xml, platform):
    """What was configured on the router after the commit that `known` records, as change
    lines: nothing for a record from before `after` was kept."""
    if "after" not in known:
        return []
    return diff.changes(known["after"], now_xml, platform)


def watch(router, token):
    """The watchdog: wait for the timer, then take an unconfirmed change back."""
    def say(text):
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {router} {token} {text}", flush=True)

    from . import cisco, models  # cisco imports this module

    known = record(router)
    if not known or known.get("token") != token:
        return
    entry, platform = core.device(router)
    whole = platform.get("restore_commands")
    time.sleep(max(0, known["deadline"] + GRACE - time.time()))
    for attempt in range(8):
        known = record(router)
        if not known or known.get("token") != token:
            return say("confirmed, or replaced by a later commit: nothing to do")
        try:
            cli_now = None if whole else cisco.cli_config(router)
            with core.netconf(router) as session:
                now_xml = session.get_config("running", core.model_filter(platform)).data_xml
                if whole:
                    # The whole configuration goes back there, and EOS gives the entries
                    # of a list in no fixed order: compared as the change list does.
                    config = still_there(known, now_xml, platform) or None
                else:
                    config = undo_config(known, now_xml, platform,
                                         models.lists(session, entry["platform"]), cli_now)
                if config is None:
                    note = ("" if whole or attempt == 0 else
                            check_and_save(session, known, cli_now, platform))
                    forget(router, token)
                    return say(("the router restored the configuration by itself"
                                if attempt == 0 else "restored") + (f". {note}" if note else ""))
                say("the change is still in place after its timer: restoring")
                load_back(session, config, platform)
        except Exception as error:  # noqa: BLE001  keep trying: nobody else will undo it
            say(f"attempt {attempt + 1} failed: {core.complaint(error)}")
        time.sleep(10)
    say("GAVE UP: the unconfirmed change may still be in place")
