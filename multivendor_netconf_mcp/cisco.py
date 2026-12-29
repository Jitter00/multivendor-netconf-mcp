"""Cisco IOS XE and IOS XR: standard NETCONF with a candidate and a confirmed commit."""
import re
import time

import paramiko
from lxml import etree
from ncclient.operations import RPCError
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoBaseException

from . import core, diff, models, rollback


def change(router_name, config_text, dry_run, confirm_timeout_secs, comment):
    """A dry run, a commit, or a confirmed commit, through the candidate configuration.
    `comment` is not passed on: these platforms have no place for it here."""
    _, platform = core.device(router_name)
    config = core.config_element(config_text, platform)
    own = platform.get("own_rollback")
    if own and rollback.record(router_name):
        return (f"Error on {router_name}: an unconfirmed change is waiting for its timer or "
                f"is being undone. Confirm it, or try again when it is gone.")
    token = None
    timed = own and not dry_run and confirm_timeout_secs > 0
    cli = cli_config(router_name) if timed else None
    with core.netconf(router_name) as session:
        try:
            with session.locked("candidate"):
                # The candidate is shared with every NETCONF client of the router: work
                # somebody left in it is theirs, and is neither discarded nor committed.
                lists = models.lists(session, core.DEVICES[router_name]["platform"])
                if diff.changes(core.read(session, "running", platform),
                                core.read(session, "candidate", platform), platform, lists):
                    return (f"Error on {router_name}: the candidate configuration holds "
                            f"uncommitted changes that are not this server's. Nothing was "
                            f"loaded.")
                try:
                    session.edit_config(target="candidate", config=config,
                                        error_option="rollback-on-error")
                    session.validate(source="candidate")
                    # Worked out under the lock for a commit as well: it is what this
                    # commit changes, which a caller can hold against its dry run.
                    before = core.read(session, "running", platform)
                    listed = "\n".join(diff.changes(
                        before, core.read(session, "candidate", platform), platform,
                        lists))
                    if dry_run:
                        note = ("" if listed else
                                " The configuration already holds this: nothing would change.")
                        return (f"Dry run: validated by {router_name}.{note}\nChanges:\n{listed}")
                    if confirm_timeout_secs > 0:
                        if own:
                            token = rollback.arm(router_name, config, before,
                                                 confirm_timeout_secs, cli=cli)
                        session.commit(confirmed=True, timeout=str(confirm_timeout_secs),
                                       persist=core.PERSIST)
                        token = None            # committed: the watchdog has work to do
                        return (f"Configuration committed on {router_name}. The router "
                                f"restores the previous configuration by itself in "
                                f"{confirm_timeout_secs} seconds unless confirm_commit is called."
                                f"\nChanges:\n{listed}")
                    session.commit()
                finally:
                    session.discard_changes()
                    if token:                   # the commit did not happen
                        rollback.forget(router_name, token)
            core.save(session, platform)
            return f"Configuration committed on {router_name}.\nChanges:\n{listed}"
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"


def _pending(session):
    try:
        session.validate(source="candidate")
    except RPCError as error:
        return error.tag == "in-use"
    return False


def confirm(router_name, comment):
    """Make the pending confirmed commit permanent, and save it."""
    _, platform = core.device(router_name)
    record = rollback.record(router_name) if platform.get("own_rollback") else None
    if platform.get("own_rollback") and (not record or time.time() >= record["deadline"]):
        return (f"Error on {router_name}: no confirmed commit is pending. If its timer ran "
                f"out, the previous configuration is restored.")
    with core.netconf(router_name) as session:
        try:
            if platform.get("confirm_needs_check") and not _pending(session):
                return (f"Error on {router_name}: no confirmed commit is pending. If its "
                        f"timer ran out, the router has restored the previous configuration.")
            session.commit(persist_id=core.PERSIST)
            if record:
                rollback.forget(router_name, record["token"])
            core.save(session, platform)
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
    return f"Commit confirmed on {router_name}."


def take_back(router_name, comment):
    """Undo the pending confirmed commit now, without waiting for its timer: IOS XE is
    told to cancel it, IOS XR to roll back to it (see _back_to_commit). Where the
    router's own rollback does not undo every change (IOS XE), what is left of the change
    is then taken back, as the watchdog would have done after the timer."""
    _, platform = core.device(router_name)
    if platform.get("rollback_to_commit"):
        return _back_to_commit(router_name, comment)
    own = platform.get("own_rollback")
    record = rollback.record(router_name) if own else None
    note = ""
    if own and record and "change" not in record:
        return (f"Error on {router_name}: an earlier version of this server made the pending "
                f"commit. It is left to its timer and that version's watchdog.")
    if own and (not record or time.time() >= record["deadline"]):
        return (f"Error on {router_name}: no confirmed commit is pending. If its timer ran "
                f"out, the previous configuration is restored.")
    with core.netconf(router_name) as session:
        try:
            try:
                session.cancel_commit(persist_id=core.PERSIST)
            except RPCError:
                if not own:
                    raise
                # The router no longer holds it as pending. What counts is whether the
                # change is still there, which is looked at next.
            if own:
                cli_now = cli_config(router_name)
                now = session.get_config("running", core.model_filter(platform)).data_xml
                config = rollback.undo_config(
                    record, now, platform,
                    models.lists(session, core.DEVICES[router_name]["platform"]), cli_now)
                if config is not None:
                    rollback.load_back(session, config, platform)
                    note = rollback.check_and_save(session, record, cli_config(router_name),
                                                   platform)
                rollback.forget(router_name, record["token"])
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
    if note:
        return f"Error on {router_name}: the change was taken back. {note}"
    return f"Rolled back on {router_name}: the configuration before the commit is restored."


def cli_config(router_name):
    """The running configuration as the command line shows it (see rollback.cli_lines), or
    None when it cannot be read. NETCONF's reading of IOS XE can lack parts of it."""
    try:
        return rollback.cli_lines(command(router_name, "show running-config"))
    except Exception:  # noqa: BLE001  the caller goes on without it, and does not save
        return None


ROLLBACK_ACT = "http://cisco.com/ns/yang/Cisco-IOS-XR-cfgmgr-rollback-act"
COMMIT_ID = re.compile(r"^\s*1\s+(\d+)\s", re.M)


def _back_to_commit(router_name, comment):
    """IOS XR (7.11) answers "ok" to a cancel-commit and leaves the commit pending until
    its timer, so the router is told to roll back to the commit instead, by its id. That
    ends the confirmed commit as well: nothing more happens when its timer runs out.
    The id is read first and the router asked afterwards whether a confirmed commit is
    pending: nothing else can be committed while one is, so the last commit is that one."""
    listed = command(router_name, "show configuration commit list 1")
    with core.netconf(router_name) as session:
        try:
            if not _pending(session):
                return (f"Error on {router_name}: no confirmed commit is pending. If its "
                        f"timer ran out, the router has restored the previous configuration.")
            found = COMMIT_ID.search(listed)
            if not found:
                return (f"Error on {router_name}: the id of the pending commit could not be "
                        f"read, so it is left to its timer.")
            call = etree.Element(f"{{{ROLLBACK_ACT}}}roll-back-configuration-to")
            etree.SubElement(call, f"{{{ROLLBACK_ACT}}}commit-id").text = found.group(1)
            if comment:
                etree.SubElement(call, f"{{{ROLLBACK_ACT}}}comment").text = comment
            session.dispatch(call)
            if _pending(session):
                return (f"Error on {router_name}: the router answered ok and the commit is "
                        f"still pending. It is left to its timer.")
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
    return f"Rolled back on {router_name}: the configuration before the commit is restored."


# How the command line says it did not take a command: a line that starts with one of
# these, under a caret that points at the word it stopped at.
REFUSED = re.compile(r"^\s*% ?(Invalid input|Incomplete command|Ambiguous command|"
                     r"Unknown command|Bad \S+ command|Unrecognized command)", re.M)


def command(router_name, command, format="text", timeout=core.TIMEOUT):
    """Run one exec command on the SSH command line."""
    entry, platform = core.device(router_name)
    how = core.login(router_name)
    port = entry.get("ssh_port", 22)
    keys = not how["password"]
    for attempt in range(core.ATTEMPTS):
        try:
            ssh = ConnectHandler(
                device_type=platform["netmiko"], host=entry["host"], port=port,
                username=entry["username"], password=how["password"], conn_timeout=20,
                use_keys=keys, key_file=how["key_file"] if keys else None,
                allow_agent=keys and not how["key_file"], ssh_config_file=how["ssh_config"],
                # An unknown host key is refused; the keys come from the one file.
                ssh_strict=how["known_hosts"] is not None,
                alt_host_keys=how["known_hosts"] is not None,
                alt_key_file=how["known_hosts"] or "")
            break
        except (NetmikoBaseException, OSError, paramiko.SSHException) as error:
            where = {"host": entry["host"], "port": port, "file": how["known_hosts"]}
            why = (core.UNKNOWN_HOST if "not found in known_hosts" in str(error) else
                   core.OTHER_KEY if "does not match" in str(error) else "")
            if why or attempt == core.ATTEMPTS - 1:     # trying again does not change a key
                raise RuntimeError(f"Connection error to {router_name}: "
                                   f"{why.format(**where) or error}") from error
            time.sleep(core.PAUSE)
    try:
        out = ssh.send_command(command, expect_string=r"[>#]\s*$", read_timeout=timeout)
        if REFUSED.search(out):                 # the command line's own answer, not output
            return f"Error on {router_name}: {' '.join(out.split())}"
        return out or "(no output)"
    finally:
        ssh.disconnect()


FACTS = {
    "iosxe": {"version": r"Cisco IOS XE Software, Version (\S+)",
              "model": r"^[Cc]isco (\S+) \(.*\) processor",
              "serial": r"Processor board ID (\S+)",
              "hostname": r"^(\S+) uptime is ", "uptime": r" uptime is (.+)"},
    "iosxr": {"version": r"Cisco IOS XR Software, Version (\S+)",
              "model": r"^cisco (.+?) \(.*\) processor",
              # the chassis, among the cards and ports of `show inventory`
              "serial": r'^NAME: "Rack 0".*\n.*SN: (\S+)', "hostname": r"^hostname (\S+)",
              "uptime": r" uptime is (.+)"},
    "eos": {"version": r"^Software image version: (\S+)", "model": r"\AArista (.+)",
            "serial": r"^Serial number: (\S+)", "hostname": r"^Hostname: (\S+)",
            "uptime": r"^Uptime: (.+)"},
}
FACTS_FROM = {"eos": ("show version", "show hostname"),
              "iosxe": ("show version",),
              "iosxr": ("show version", "show inventory", "show running-config hostname")}


def read_facts(platform_name, text):
    """The facts in the output of the platform's show commands; "" for one not found."""
    found = {}
    for fact, pattern in FACTS[platform_name].items():
        match = re.search(pattern, text, re.M)
        found[fact] = match.group(1).strip() if match else ""
    return found


def facts(router_name):
    """What the router is, read from its show commands."""
    name = core.device(router_name)[0]["platform"]
    return read_facts(name, "\n".join(command(router_name, each) for each in FACTS_FROM[name]))


def state(router_name, filter_xml, timeout=core.TIMEOUT):
    """Operational state over NETCONF: a <get> limited by a subtree filter."""
    subtree = ("subtree", etree.tostring(core.parse(filter_xml, "filter_xml")).decode())
    with core.netconf(router_name, timeout) as session:
        try:
            reply = session.get(filter=subtree).data_ele
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
    return etree.tostring(reply, pretty_print=True).decode()
