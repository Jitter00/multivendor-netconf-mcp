"""The server's own rollback, for a platform without a confirmed commit: Arista EOS, where
the timer is a job the server leaves in the switch's scheduler."""
import json
import secrets
import subprocess
import sys
import time

from . import core, diff

GRACE = 15          # seconds after the router's timer before the watchdog looks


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


def still_there(known, now_xml, platform):
    """The lines of a recorded change that the configuration still holds, where the whole
    configuration is put back and not the parts the change touched. A switch that put it
    back by itself may differ from before in what it derives (an empty container here, a
    default there): that is not the change, and restoring once more does not take it away.
    A record written before changes were kept with it counts every difference."""
    lines = diff.changes(known["before"], now_xml, platform)
    own = known.get("lines")
    return lines if own is None else [line for line in lines if line in own]


def load_back(session, platform):
    """Commit the copy of the whole configuration that the platform keeps, and save it."""
    with session.locked("candidate"):
        session.discard_changes()
        core.edit(session, None, platform["restore_commands"])
        session.commit()
    core.save(session, platform)


def arm(router, before_xml, seconds, lines=None):
    """Record a timed commit that is about to be made and start its watchdog. `lines` is
    the change as diff.changes() lists it without list keys from the models."""
    token = secrets.token_hex(8)
    path = records() / f"{router}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"router": router, "token": token,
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
                # The whole configuration goes back, and EOS gives the entries of a list
                # in no fixed order: compared as the change list does.
                now_xml = core.read(session, "running", platform)
                if not still_there(known, now_xml, platform):
                    forget(router, token)
                    return say("the router restored the configuration by itself"
                               if attempt == 0 else "restored")
                say("the change is still in place after its timer: restoring")
                load_back(session, platform)
        except Exception as error:  # noqa: BLE001  keep trying: nobody else will undo it
            say(f"attempt {attempt + 1} failed: {core.complaint(error)}")
        time.sleep(10)
    say("GAVE UP: the unconfirmed change may still be in place")
