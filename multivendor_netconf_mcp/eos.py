"""Arista EOS: a candidate and a commit over NETCONF, in the OpenConfig models, and a
rollback timer that is a job in the switch's own scheduler.

EOS has no confirmed commit over NETCONF: it answers "ok" to a <commit> with <confirmed/>
and commits for good. Its <edit-config> does take lines for the command line next to the
XML, applied in the same commit. A timed commit uses that: with the change go a line that
copies the running configuration to the switch's flash and a line that has the scheduler
replace the configuration with that copy when the timer runs out. The copy does not hold
the job, so putting it back removes the job too; confirming removes the job. The switch
undoes the change by itself, whatever has become of the server or of the way to it, and
with it anything else that was committed meanwhile, as a rollback on Junos does. The
server's watchdog looks afterwards and loads the copy itself if the switch did not.

Found on cEOS-lab 4.35.0F:
- <validate> and <cancel-commit> end the session; they are not sent.
- The switch checks a change in two places: a value the model does not take is refused by
  the edit, and a setting the switch does not have by the commit. A dry run finds the
  first kind only.
- A commit can answer "ok" and apply less than the candidate held (removing a BGP
  process's AS number and neighbours, but not the process, changes nothing). The change
  list of a commit is therefore read back from the running configuration.
- A session whose edit was refused is closed by the switch. Its lock goes with it.
- A configuration session somebody has open on the command line holds the candidate's lock.
- The login needs a role that may configure `schedule` (network-admin).
"""
import datetime
import re
import time

from ncclient.operations import RPCError

from . import cisco, core, diff, models, rollback

command, facts, state = cisco.command, cisco.facts, cisco.state
SHORTEST = 10           # seconds: the job's time is set on the switch's clock, read first
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
CLOCK = re.compile(rf"^\w+ +({'|'.join(MONTHS)}) +(\d+) +(\d+):(\d+):(\d+) +(\d+)", re.M)


def job(router_name, seconds):
    """The lines that go with a timed commit: copy the running configuration, and have
    the scheduler put the copy back when that many seconds have gone by. The scheduler
    goes by the switch's own time of day, which `show clock` gives; over NETCONF the time
    is in UTC whatever the switch's time zone, and up to ten seconds old. The job would
    run again a day later; putting the copy back removes it."""
    shown = CLOCK.search(command(router_name, "show clock"))
    if not shown:
        raise ValueError("the switch's clock could not be read with `show clock`")
    month, day, hour, minute, second, year = shown.groups()
    at = datetime.datetime(int(year), MONTHS.index(month) + 1, int(day), int(hour),
                           int(minute), int(second)) + datetime.timedelta(seconds=seconds)
    return (f"copy running-config {core.EOS_COPY}",
            f"schedule {core.EOS_JOB} at {at:%H:%M:%S} {at:%m/%d/%Y} interval 1440 timeout 5 "
            f"max-log-files 1 command configure replace {core.EOS_COPY}")


def change(router_name, config_text, dry_run, confirm_timeout_secs, comment):
    """A dry run, a commit, or a commit the switch undoes by itself unless it is confirmed.
    `comment` is not passed on: NETCONF has no place for it here."""
    _, platform = core.device(router_name)
    config = core.config_element(config_text, platform)
    timed = confirm_timeout_secs > 0 and not dry_run
    if timed and confirm_timeout_secs < SHORTEST:
        return (f"Error on {router_name}: the shortest timer on this platform is {SHORTEST} "
                f"seconds.")
    if rollback.record(router_name):
        return (f"Error on {router_name}: an unconfirmed change is waiting for its timer or "
                f"is being undone. Confirm it, or try again when it is gone.")
    token = None
    with core.netconf(router_name) as session:
        lists = models.lists(session, core.DEVICES[router_name]["platform"])
        try:
            session.lock("candidate")
            session.discard_changes()
            session.edit_config(target="candidate", config=config)
            before = core.read(session, "running", platform)
            wanted = core.read(session, "candidate", platform)
            held = diff.changes(before, wanted, platform, lists)
            if dry_run:
                note = ("" if held else
                        " The configuration already holds this: nothing would change.")
                return (f"Dry run: accepted by {router_name}. The switch checks the rest "
                        f"when it commits.{note}\nChanges:\n" + "\n".join(held))
            if timed:
                token = rollback.arm(router_name, config, before, confirm_timeout_secs,
                                     diff.changes(before, wanted, platform))
                # Last, so that the timer starts as near to the commit as can be.
                core.edit(session, None, job(router_name, confirm_timeout_secs))
            session.commit()
            armed, token, was_timed = token, None, token is not None
            # The switch adds settings of its own to what it applies, so the running
            # configuration holds more than the change did; what counts is what it lacks.
            after = core.read(session, "running", platform)
            if armed:
                rollback.settle(router_name, armed, after)
            done = diff.changes(before, after, platform, lists)
            left = [line for line in held if line not in done]
            listed = "\n".join(line for line in held if line in done)
            if left:
                listed += ("\nNot applied, although the switch answered ok:\n"
                           + "\n".join(left))
            if was_timed:
                return (f"Configuration committed on {router_name}. The router restores the "
                        f"previous configuration by itself in {confirm_timeout_secs} seconds "
                        f"unless confirm_commit is called.\nChanges:\n{listed}")
            core.save(session, platform)
            return f"Configuration committed on {router_name}.\nChanges:\n{listed}"
        except (RPCError, ValueError) as error:
            return f"Error on {router_name}: {core.complaint(error)}"
        finally:
            if token:                           # the commit did not happen
                rollback.forget(router_name, token)
            _leave(session)


def _leave(session):
    """Empty the candidate and give its lock back, on a session that may be gone: the
    switch closes one whose edit it refused, and frees the lock itself."""
    for step in (session.discard_changes, lambda: session.unlock("candidate")):
        if not session.connected:
            return
        try:
            step()
        except RPCError:                        # the lock was never ours
            pass
        except Exception:  # noqa: BLE001  the switch closed the session meanwhile
            session._session.close()
            return


def confirm(router_name, comment):
    """Make the unconfirmed commit permanent: take the job out of the scheduler, and save."""
    _, platform = core.device(router_name)
    record = rollback.record(router_name)
    gone = (f"Error on {router_name}: no confirmed commit is pending. If its timer ran "
            f"out, the router has restored the previous configuration.")
    if not record or time.time() >= record["deadline"]:
        return gone
    with core.netconf(router_name) as session:
        try:
            session.lock("candidate")
            # The timer puts back a copy of the whole configuration: what somebody else
            # configured during it would be saved with the change by a confirm, and lost
            # without one. Neither is this server's to decide.
            now = core.read(session, "running", platform)
            if record.get("lines") != [] and not rollback.still_there(record, now, platform):
                return gone                     # the job has run: that is not a change
            other = rollback.meanwhile(record, now, platform)
            if other:
                return (f"Error on {router_name}: not confirmed. The configuration was "
                        f"changed after this commit, not by it:\n" + "\n".join(other)
                        + "\nIf the timer runs out, the switch puts back the configuration "
                          "from before the commit, and these go with it. A person has to "
                          "decide: confirm on the switch (`no schedule "
                        + core.EOS_JOB + "` and `write memory`) to keep both, or let the "
                          "timer run.")
            session.discard_changes()
            core.edit(session, None, (f"no schedule {core.EOS_JOB}",))
            session.commit()
            # The switch's clock may be ahead of the server's: the job may have run. It has
            # if none of the change's own lines is left. A change that changed nothing
            # has no lines to look for, and is confirmed as any other.
            now = core.read(session, "running", platform)
            if record.get("lines") != [] and not rollback.still_there(record, now, platform):
                return gone
            core.save(session, platform)
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
        finally:
            _leave(session)
    rollback.forget(router_name, record["token"])
    return f"Commit confirmed on {router_name}."


def take_back(router_name, comment):
    """Undo the unconfirmed commit now, without waiting for its timer: load the copy of
    the configuration that the switch's job would have put back. The copy does not hold
    the job, so the job goes with it."""
    _, platform = core.device(router_name)
    record = rollback.record(router_name)
    if not record or time.time() >= record["deadline"]:
        return (f"Error on {router_name}: no confirmed commit is pending. If its timer ran "
                f"out, the router has restored the previous configuration.")
    with core.netconf(router_name) as session:
        try:
            session.lock("candidate")
            session.discard_changes()
            core.edit(session, None, platform["restore_commands"])
            session.commit()
            now = core.read(session, "running", platform)
            left = rollback.still_there(record, now, platform) if record.get("lines") else []
            if left:
                return (f"Error on {router_name}: the switch answered ok and still holds "
                        f"part of the change. Its own job and the server's watchdog put "
                        f"the copy back when the timer runs out.\nStill there:\n"
                        + "\n".join(left))
            core.save(session, platform)
        except RPCError as error:
            return f"Error on {router_name}: {core.complaint(error)}"
        finally:
            _leave(session)
    rollback.forget(router_name, record["token"])
    return f"Rolled back on {router_name}: the configuration before the commit is restored."
