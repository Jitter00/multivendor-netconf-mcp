"""The server's own rollback, for platforms whose timer cannot be relied on: IOS XE, and
Arista EOS, where the timer is a job the server leaves in the switch's scheduler."""
import copy
import json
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


def _same(one, other):
    return [etree.tostring(e, method="c14n") for e in one] == \
           [etree.tostring(e, method="c14n") for e in other]


def restore_config(before_xml, now_xml, touched, platform):
    """A <config> that puts the touched parts of the model back as they were in before_xml,
    or None when they already are. `touched` names each part by the tags of its top-level
    element and of the part itself. Each part is replaced whole; an entry that was not
    there before is removed."""
    old, new = _models(before_xml, platform), _models(now_xml, platform)
    if not old and not new:
        raise ValueError("the router's reply does not hold its configuration model")
    tops = {}
    for part in touched:
        if isinstance(part, str):               # a record written before parts named their top
            part = [next(iter(old or new)), part]
        above, tag = part
        was = old[above].findall(tag) if above in old else []
        now = new[above].findall(tag) if above in new else []
        if _same(was, now):
            continue
        top = tops.setdefault(above, etree.Element(above))
        # A list's entries are told apart by their key; anything else is one container.
        keyed = (len(was) > 1 or len(now) > 1
                 or any(len(e) and core.KEY_LEAF.search(core.name(e[0])) for e in was + now))
        keys = {diff.entry_key(element) for element in was} if keyed else ({None} if was else set())
        for element in now:
            key = diff.entry_key(element) if keyed else None
            if key not in keys:
                gone = etree.SubElement(top, tag)
                gone.set(OPERATION, "remove")
                if key is not None:
                    gone.append(copy.deepcopy(element[0]))
        for element in was:
            back = copy.deepcopy(element)
            back.set(OPERATION, "replace")
            top.append(back)
    if not tops:
        return None
    config = etree.Element(f"{{{core.BASE}}}config", nsmap={"nc": core.BASE})
    config.extend(tops.values())
    return config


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
    copy of the whole configuration, that copy. Then save."""
    with session.locked("candidate"):
        session.discard_changes()
        if platform.get("restore_commands"):    # the whole configuration, as it was saved
            core.edit(session, None, platform["restore_commands"])
        else:
            session.edit_config(target="candidate", config=config,
                                error_option="rollback-on-error")
        session.commit()
    core.save(session, platform)


def arm(router, config, before_xml, seconds, lines=None):
    """Record a timed commit that is about to be made and start its watchdog. `lines` is
    the change as diff.changes() lists it without list keys from the models, for a
    platform whose watchdog compares whole configurations."""
    token = secrets.token_hex(8)
    touched = [list(part) for part in dict.fromkeys(
        (top.tag, child.tag) for top in config for child in top)]
    path = records() / f"{router}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"router": router, "token": token, "touched": touched,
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
    """The watchdog: wait for the timer, then restore what an unconfirmed change touched."""
    def say(text):
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {router} {token} {text}", flush=True)

    known = record(router)
    if not known or known.get("token") != token:
        return
    _, platform = core.device(router)
    time.sleep(max(0, known["deadline"] + GRACE - time.time()))
    for attempt in range(8):
        known = record(router)
        if not known or known.get("token") != token:
            return say("confirmed, or replaced by a later commit: nothing to do")
        try:
            with core.netconf(router) as session:
                now_xml = session.get_config("running", core.model_filter(platform)).data_xml
                if platform.get("restore_commands"):
                    # The whole configuration goes back there, and EOS gives the entries
                    # of a list in no fixed order: compared as the change list does.
                    config = still_there(known, now_xml, platform) or None
                else:
                    config = restore_config(known["before"], now_xml, known["touched"],
                                            platform)
                if config is None:
                    forget(router, token)
                    return say("the router restored the configuration by itself"
                               if attempt == 0 else "restored")
                say("the change is still in place after its timer: restoring")
                load_back(session, config, platform)
        except Exception as error:  # noqa: BLE001  keep trying: nobody else will undo it
            say(f"attempt {attempt + 1} failed: {core.complaint(error)}")
        time.sleep(10)
    say("GAVE UP: the unconfirmed change may still be in place")
