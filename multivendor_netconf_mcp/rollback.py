"""The server's own rollback, for platforms whose timer cannot be relied on (IOS XE)."""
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


def _model(reply_xml, platform):
    """The element that holds the platform's model in a <get-config> reply."""
    for top in core.parse(reply_xml, "the router's reply"):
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
    if not len(top):
        return None
    config = etree.Element(f"{{{core.BASE}}}config", nsmap={"nc": core.BASE})
    config.append(top)
    return config


def arm(router, config, before_xml, seconds):
    """Record a timed commit that is about to be made and start its watchdog."""
    token = secrets.token_hex(8)
    touched = list(dict.fromkeys(child.tag for top in config for child in top))
    path = records() / f"{router}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"router": router, "token": token, "touched": touched,
                                "deadline": time.time() + seconds, "before": before_xml}))
    with open(records() / "watchdog.log", "a") as log:
        subprocess.Popen([sys.executable, "-m", "multivendor_netconf_mcp", "-f",
                          core.DEVICES_FILE, "--watch", router, token],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return token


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
                config = restore_config(known["before"], now_xml, known["touched"], platform)
                if config is None:
                    forget(router, token)
                    return say("the router restored the configuration by itself"
                               if attempt == 0 else "restored")
                say("the change is still in place after its timer: restoring")
                with session.locked("candidate"):
                    session.discard_changes()
                    session.edit_config(target="candidate", config=config,
                                        error_option="rollback-on-error")
                    session.commit()
                core.save(session, platform)
        except Exception as error:  # noqa: BLE001  keep trying: nobody else will undo it
            say(f"attempt {attempt + 1} failed: {core.complaint(error)}")
        time.sleep(10)
    say("GAVE UP: the unconfirmed change may still be in place")
