"""Junos: its own calls for loading, committing and running commands."""
import re

from lxml import etree
from ncclient.operations import RPCError

from . import core, diff, models


def _reply(session, rpc):
    """Send one of Junos's own calls; the reply as an element."""
    return etree.fromstring(session.dispatch(etree.fromstring(rpc)).xml.encode(), core.PARSER)


def _texts(element, name):
    return [(e.text or "").strip() for e in element.iter()
            if isinstance(e.tag, str) and core.name(e) == name]


NO_MARKER = (20, 4)     # the newest release checked that has no <commit-confirmed>


def release(session):
    """The router's Junos release as (major, minor), from 20.4R3.8; None if not told."""
    reply = _reply(session, "<get-software-information/>")
    found = re.match(r"(\d+)\.(\d+)", next(iter(_texts(reply, "junos-version")), ""))
    return (int(found.group(1)), int(found.group(2))) if found else None


def pending(session, entry):
    """Whether the latest commit is a confirmed commit still waiting. Junos marks it with
    <commit-confirmed>rollback pending</commit-confirmed>. Releases without that element
    (20.4 and older) are told by the commit's comment, which there does not outlive the
    confirm. The router's release says which it is; "legacy_pending" in its entry, true or
    false, decides in place of the release."""
    reply = _reply(session, "<get-commit-information/>")
    latest = next((e for e in reply.iter()
                   if isinstance(e.tag, str) and core.name(e) == "commit-history"), None)
    if latest is None:
        return False
    if "rollback pending" in _texts(latest, "commit-confirmed"):
        return True
    if not any(text.startswith("commit confirmed, rollback in")
               for text in _texts(latest, "comment")):
        return False
    if "legacy_pending" in entry:
        return bool(entry["legacy_pending"])
    told = release(session)
    return told is not None and told <= NO_MARKER


SET = ("set", "delete", "activate", "deactivate", "rename", "copy", "insert", "protect",
       "unprotect", "annotate", "replace")


def braces(config_text):
    """Whether the text is configuration in braces and not lines of set commands: no
    line of it starts with one of their words."""
    lines = [line.split() for line in config_text.splitlines() if line.strip()]
    return bool(lines) and not any(line[0] in SET for line in lines)


def load(session, config_text, platform):
    """Load a change into the candidate: XML, lines of set commands, or the configuration
    in braces as `show configuration` prints it, which is merged."""
    if config_text.lstrip().startswith("<"):
        root = core.parse(config_text, "config_text")
        for element in root.iter():             # <configuration> is accepted without xmlns
            if isinstance(element.tag, str) and not etree.QName(element).namespace:
                element.tag = f"{{{core.XNM}}}{element.tag}"
        if core.name(root) == "config":
            root.tag = f"{{{core.BASE}}}config"
        session.edit_config(target="candidate",
                            config=core.config_element(etree.tostring(root).decode(), platform))
        return
    if braces(config_text):
        load = etree.Element("load-configuration", action="merge", format="text")
        etree.SubElement(load, "configuration-text").text = config_text
    else:
        load = etree.Element("load-configuration", action="set", format="text")
        etree.SubElement(load, "configuration-set").text = config_text
    _loaded(session, load)


def _loaded(session, load):
    """Send a <load-configuration>; ValueError with what the router said against it."""
    reply = etree.fromstring(session.dispatch(load).xml.encode(), core.PARSER)
    errors = [" / ".join(_texts(error, "error-message") + _texts(error, "bad-element"))
              for error in reply.iter()
              if isinstance(error.tag, str) and core.name(error) == "rpc-error"
              and "error" in _texts(error, "error-severity")]
    if errors:
        raise ValueError("; ".join(errors))


def commit(session, minutes=0, comment=""):
    commit = etree.Element("commit-configuration")
    if minutes:
        etree.SubElement(commit, "confirmed")
        etree.SubElement(commit, "confirm-timeout").text = str(minutes)
    if comment:
        etree.SubElement(commit, "log").text = comment
    session.dispatch(commit)


def change(router, config_text, dry_run, seconds, comment):
    entry, platform = core.device(router)
    with core.netconf(router) as session:
        try:
            with session.locked("candidate"):
                # Any commit makes a pending confirmed commit permanent.
                if not dry_run and pending(session, entry):
                    return (f"Error on {router}: a confirmed commit is waiting to be "
                            f"confirmed or rolled back. Confirm it, or try again when it "
                            f"is gone.")
                lists = models.lists(session, entry["platform"])
                before = core.read(session, "running", platform)
                # The candidate is shared with everybody who configures the router.
                if diff.changes(before, core.read(session, "candidate", platform), platform,
                                lists):
                    return (f"Error on {router}: the candidate configuration holds "
                            f"uncommitted changes that are not this server's. Nothing was "
                            f"loaded.")
                try:
                    load(session, config_text, platform)
                    session.validate(source="candidate")
                    listed = "\n".join(diff.changes(
                        before, core.read(session, "candidate", platform), platform, lists))
                    if dry_run:
                        note = ("" if listed else
                                " The configuration already holds this: nothing would change.")
                        return f"Dry run: validated by {router}.{note}\nChanges:\n{listed}"
                    if not listed:                # a commit would start no timer to confirm
                        return (f"Error on {router}: nothing to commit, the configuration "
                                f"already holds this.")
                    minutes = -(-seconds // 60) if seconds > 0 else 0
                    commit(session, minutes, comment)
                    if minutes:
                        return (f"Configuration committed on {router}. The router restores "
                                f"the previous configuration by itself in {minutes} "
                                f"minutes unless confirm_commit is called.\nChanges:\n{listed}")
                    return f"Configuration committed on {router}.\nChanges:\n{listed}"
                finally:
                    session.discard_changes()   # the candidate was the running one before
        except (RPCError, ValueError) as error:
            return f"Error on {router}: {core.complaint(error)}"


def confirm(router, comment):
    entry, platform = core.device(router)
    with core.netconf(router) as session:
        try:
            with session.locked("candidate"):
                if not pending(session, entry):
                    return (f"Error on {router}: no confirmed commit is pending. If its "
                            f"timer ran out, the router has restored the previous "
                            f"configuration.")
                if diff.changes(session.get_config("running", core.model_filter(platform)).data_xml,
                           session.get_config("candidate", core.model_filter(platform)).data_xml,
                           platform):
                    return (f"Error on {router}: the candidate configuration holds "
                            f"uncommitted changes, which a confirm would commit with it. "
                            f"Nothing was confirmed.")
                commit(session, comment=comment)
        except RPCError as error:
            return f"Error on {router}: {core.complaint(error)}"
    return f"Commit confirmed on {router}."


def take_back(router, comment):
    """Undo the pending confirmed commit now, without waiting for its timer: rollback 1,
    the configuration before that commit, is loaded and committed. Only while a confirmed
    commit is pending: otherwise rollback 1 is some other change, which was confirmed."""
    entry, platform = core.device(router)
    with core.netconf(router) as session:
        try:
            with session.locked("candidate"):
                if not pending(session, entry):
                    return (f"Error on {router}: no confirmed commit is pending. If its "
                            f"timer ran out, the router has restored the previous "
                            f"configuration.")
                lists = models.lists(session, entry["platform"])
                running = core.read(session, "running", platform)
                if diff.changes(running, core.read(session, "candidate", platform), platform,
                                lists):
                    return (f"Error on {router}: the candidate configuration holds "
                            f"uncommitted changes that are not this server's. Nothing was "
                            f"rolled back.")
                try:
                    _loaded(session, etree.Element("load-configuration", rollback="1"))
                    listed = "\n".join(diff.changes(
                        running, core.read(session, "candidate", platform), platform, lists))
                    if not listed:
                        return (f"Error on {router}: rollback 1 is the running "
                                f"configuration, so there is nothing to put back. Nothing "
                                f"was committed, and the pending commit keeps its timer.")
                    commit(session, comment=comment)
                finally:
                    session.discard_changes()
        except (RPCError, ValueError) as error:
            return f"Error on {router}: {core.complaint(error)}"
    return (f"Rolled back on {router}: the configuration before the commit is active "
            f"again.\nChanges:\n{listed}")


def command(router, command, format="text", timeout=core.TIMEOUT):
    """Run one exec command. Junos takes it over NETCONF too."""
    ask = etree.Element("command", format=format)
    ask.text = command
    with core.netconf(router, timeout) as session:
        try:
            reply = etree.fromstring(session.dispatch(ask).xml.encode(), core.PARSER)
        except RPCError as error:
            return f"Error on {router}: {core.complaint(error)}"
    if format == "xml":
        return "".join(etree.tostring(child, pretty_print=True).decode()
                       for child in reply) or "(no output)"
    return "".join(reply.itertext()).strip("\n") or "(no output)"


def config(router, filter_xml, format, rollback, timeout=core.TIMEOUT):
    """The committed configuration as set commands or in braces, or the router's text diff
    against one of its rollbacks."""
    ask = etree.Element("get-configuration", database="committed", format=format)
    if rollback >= 0:
        ask = etree.Element("get-configuration", compare="rollback", rollback=str(rollback),
                            format="text")
    elif filter_xml.strip():
        ask.append(core.parse(filter_xml, "filter_xml"))
    with core.netconf(router, timeout) as session:
        try:
            reply = etree.fromstring(session.dispatch(ask).xml.encode(), core.PARSER)
        except RPCError as error:
            return f"Error on {router}: {core.complaint(error)}"
    return "".join(reply.itertext()).strip("\n") or "(nothing differs)"


def facts(router):
    """What the router is: name, model, software, serial number and when it booted."""
    with core.netconf(router) as session:
        software = _reply(session, "<get-software-information/>")
        chassis = _reply(session, "<get-chassis-inventory/>")
        uptime = _reply(session, "<get-system-uptime-information/>")

    def first(reply, name):
        return next(iter(_texts(reply, name)), "")
    return {"hostname": first(software, "host-name"), "model": first(software, "product-model"),
            "version": first(software, "junos-version"),
            "serial": first(chassis, "serial-number"),
            "booted": next((first(element, "date-time") for element in uptime.iter()
                            if isinstance(element.tag, str)
                            and core.name(element) == "system-booted-time"), "")}
