# Arista EOS

The same server and tools drive Arista switches over NETCONF: `"platform": "eos"` in
`devices.json`. Show commands go over the SSH command line, with the same login as NETCONF.
`--models` works the same way.

On the switch, NETCONF has to be on:

    management api netconf
       transport ssh default

and the login needs a role that may configure `schedule` (`network-admin`): the rollback
timer is a job in the switch's scheduler.

What follows was found on cEOS-lab 4.35.0F, two switches in containerlab.

## What differs from Junos

| | EOS |
|---|---|
| A change | XML in the OpenConfig models, as `get_config` returns it |
| A change line | `+ interfaces interface[Ethernet1] config description = to eos2` |
| Timer | seconds, 10 at least |
| Confirmed commit | none over NETCONF; a job in the switch's scheduler, see below |
| Saving | a commit without a timer and a confirm also save to the startup configuration |
| Commit comment | not passed on |

To remove something, put `nc:operation="remove"` on its element
(`xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0"`). A change in another model (Arista's
own `arista` tree) is refused: the dry run compares the OpenConfig models. What EOS does
not show through OpenConfig cannot be read or changed here.

## The rollback timer

EOS has no confirmed commit over NETCONF. A `<commit>` with `<confirmed/>` is answered `ok`
and committed for good: 25 seconds after a 15-second timer the change was still there, with
and without a persist id. The command line has one (`configure session`, `commit timer`),
but a change sent over NETCONF cannot be put into such a session, and a session waiting for
its timer blocks every NETCONF commit.

What EOS does have is its own addition to `<edit-config>`: lines for the command line,
next to the XML, applied in the same commit. A timed commit uses it. With the change go two
lines the server writes:

    copy running-config flash:netconf-mcp-rollback.cfg
    schedule netconf-mcp-rollback at 15:29:27 12/05/2026 interval 1440 timeout 5 max-log-files 1 command configure replace flash:netconf-mcp-rollback.cfg

The first keeps the configuration as it is before the change. The second has the switch
replace its configuration with that copy when the timer runs out. The copy does not hold
the job, so putting it back removes the job as well. `confirm_commit` removes the job and
saves. `rollback_commit` loads the copy itself, before the timer: the job goes with it.
(Not run on a switch yet.)

- **The switch undoes the change by itself**, whatever has become of the server or of the
  way to it. A 20-second timer restored the configuration 21 seconds after the call, with
  the switch's clock in UTC, in New York's time zone and in Kolkata's.
- **The whole configuration goes back**, and with it anything somebody else committed
  meanwhile, as a rollback on Junos does.
- **The job's time is set on the switch's own clock**, read with `show clock` just before
  the commit. Over NETCONF the time is in UTC whatever the time zone, and up to ten
  seconds old.
- **A restart before the timer runs out** starts from the startup configuration, which
  does not hold the change: a timed commit is not saved.
- **The server looks afterwards.** Fifteen seconds after the timer its watchdog compares
  the configuration with the one from before the change, and loads the copy itself if the
  switch still holds a line of the change. With the job taken out by hand, it restored the
  configuration 41 seconds after a 15-second timer. It looks for the change's own lines
  only: a switch that put its configuration back can differ from before in what it derives
  (an empty container was gone on one), and loading the copy again does not change that.
- **While a timed commit is unconfirmed the server refuses another change**, from its own
  record. Somebody on the command line is not held back, and sees the job in the
  configuration (`show schedule summary`).
- **Lines for the command line come from the server only.** Nothing in `config_text` ends
  up there: its top-level elements have to be OpenConfig's.

## How EOS behaved

- **The switch checks a change in two places.** A value the model does not take (an MTU of
  `banana`) is refused by the edit. A setting the switch does not have (an MTU of 9000 on a
  cEOS port: `l2 mtu 9000` is not a command there) passes the edit and is refused by the
  commit, with nothing applied. `<validate>` ends the session and is not sent. A dry run
  therefore finds the first kind only, and says so.
- **A commit can answer `ok` and apply less than the candidate held.** Removing the
  `<global>` and `<neighbors>` of a BGP process, but not the process, shows as removals in
  the candidate and changes nothing; removing `<bgp>` itself works. The server reads the
  running configuration back after a commit, lists under `Changes` only what is there, and
  the rest under `Not applied, although the switch answered ok`.
- **The switch adds settings of its own** to what it applies: a new BGP neighbour gains
  its address families. They are in the running configuration and not in the change list.
- **The entries of a list come in no fixed order**, and the order changes when the
  configuration is replaced.
- **A session whose edit was refused is closed by the switch**, and its lock freed. The
  next call opens a new one.
- **A configuration session open on the command line holds the candidate's lock.** A
  change is then refused with `Lock already held by session ID 0`.
- **`<cancel-commit>` ends the session.** The server never sends it.
- **The YANG modules name what they import in quotes**, and the switch serves the IETF
  modules they need too. `--models` took 35 seconds and found 261 lists.

## Limits

- Tried on cEOS-lab only, with a password. Host keys were checked: a switch whose key is
  in the file was let in, on both ports, and one whose key is not was refused. A hardware
  switch, vEOS and an SSH key were not tried.
- `get_facts` reads `show version` and `show hostname` by pattern. cEOS-lab has no
  hardware model beyond its name.
- The copy of the configuration stays on the switch's flash, next to the startup
  configuration, and is overwritten by the next timed commit.
- The scheduler keeps a log of the job under `flash:schedule/netconf-mcp-rollback/`.
- If the switch's clock is set back or forward during the timer, the job runs when the new
  clock says. The server's watchdog goes by the server's clock.
