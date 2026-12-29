# Cisco IOS XE and IOS XR

The same server and tools drive Cisco routers over NETCONF: `"platform": "iosxe"` or
`"iosxr"` in `devices.json`. Show commands go over the SSH command line there, with the same
login as NETCONF. `--models` works the same way.

The login is a `"password"` (or `"password_env"`), or an SSH key. A key was tried on IOS XE
17.13, with an RSA key whose fingerprint is under `ip ssh pubkey-chain` for the user: it
logs in to both NETCONF and the command line. On IOS XR only a password was tried.

On the routers, IOS XE needs `netconf-yang` and `netconf-yang feature candidate-datastore`;
IOS XR needs `netconf-yang agent ssh` and `ssh server netconf vrf default`.

What follows was found on a Catalyst 8000V with IOS XE 17.13.1 and an IOS XRv 9000 with
IOS XR 7.11.1, in Cisco Modeling Labs.

## What differs from Junos

| | IOS XE | IOS XR |
|---|---|---|
| A change | XML in the `Cisco-IOS-XE-native` model | XML in the `Cisco-IOS-XR-um-*` (unified) models |
| A change line | `+ interface GigabitEthernet[2] description = to xe2` | `+ interfaces interface[GigabitEthernet0/0/0/0] description = to xr2` |
| Timer | seconds | seconds |
| Confirmed commit | NETCONF confirmed commit with a persist id; needs `netconf-yang feature candidate-datastore` | the same |
| Saving | a commit without a timer and a confirm also save to the startup configuration | a commit is kept across a restart |
| Commit comment | not passed on | not passed on |

To remove something, put `nc:operation="remove"` on its element
(`xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0"`). A change written in another model
(IETF, OpenConfig, the older `Cisco-IOS-XR-*-cfg` family) is refused: the routers show one
configuration through several models, and the dry run compares one of them.

## How IOS XE behaved

- **On 17.13 the router's timer does not undo a BGP change.** A change under `router bgp`
  that is committed with a timer and left unconfirmed is still in the running configuration
  afterwards, and `cancel-commit` answers `ok` and leaves it too. Changes such as an
  interface description or a static route are rolled back. The server therefore keeps the
  change, and the configuration from before it, and starts a watchdog that outlives it:
  fifteen seconds after the timer, if the change was not confirmed and is still there, it
  takes back what the change wrote, and nothing else. If the machine running the server
  goes down before the timer, nothing undoes the change.
- **The NETCONF reading can lack configuration that the router has.** With `network`,
  `redistribute` and a neighbour's route map directly under `router bgp`, the command line
  shows them and `get_config` does not, however long one waits. They appear once an
  `address-family ipv4` exists. Up to 0.5.1 the watchdog and `rollback_commit` replaced the
  whole of `router` with such a reading: taking back one `network` under a new address
  family deleted those three lines and saved that to startup.
- **After taking a change back, the server compares with the command line** and saves to
  startup only if every line from before the change is still there. If one is missing, or
  the command line could not be read, it does not save and says so, in the reply of
  `rollback_commit` or in `watchdog.log`. A line that IOS XE moved under an address family
  is not missing: the router keeps the new form, which means the same.
- **The rollback was on time** otherwise: 60-second timers restored the configuration
  after 61 to 65 seconds.
- **Without a persist id, closing the session rolls the change back at once.**
- **A pending confirmed commit locks the configuration** for other NETCONF sessions.
- **The candidate is shared between sessions.** The server takes its lock for every dry
  run and commit and empties it first.
- **Some `show` commands write, clear or probe, with no pipe**: `show logging process ios
  to-file bootflash:x` wrote the file. `| redirect`, `| tee` and `| append` write files too.
- **A carriage return inside a command starts a second command** on the SSH command line.

## How IOS XR behaved

- **Every setting shows in two model families**, and a write through either shows in both.
- **The candidate is private to a session.**
- **The router's validation checks the model only.** A BGP neighbour pointing at a route
  policy that does not exist passes the dry run and fails at the commit, with nothing
  applied.
- **The rollback was a little late**: 60-second timers restored the configuration after
  60 to 69 seconds.
- **The router answers "ok" to a confirm when nothing is pending.** The server asks first
  whether a confirmed commit is pending and reports an error if not.
- **`cancel-commit` with a persist id does not cancel.** The router answers `ok`, stops
  refusing to validate, and still holds the change until the timer. `rollback_commit`
  uses the router's own `roll-back-configuration-to` call with the id of the pending
  commit instead: the change was gone in about two seconds, and nothing more happened
  when the timer of the commit ran out.
- **New SSH connections are rate-limited** to about one a second by default
  (`ssh server rate-limit`); the server retries.
- **`| file` writes a command's output to a file**, and `show tech-support` writes an
  archive to the router's disk with no pipe at all.
- **A router takes about nine minutes to open NETCONF** after boot, and another minute
  before changes to interfaces take effect.

## Limits

- The server refuses a command with a pipe, which stops `| redirect`, `| tee`, `| append`
  and `| file`. Any other exec command is passed to the router as it comes, including the
  ones above that write files with no pipe.
- A command the command line does not take (`% Invalid input`, `% Incomplete command`,
  `% Ambiguous command`) is returned as an error, like one Junos refuses. A command that
  ran and has nothing to show (`% BGP not active`) is output.
- `format` and `compare_rollback` are for Junos; these platforms give text from commands
  and XML from `get_config`.
- `get_facts` reads `show version` (and on IOS XR `show inventory` and the hostname)
  by pattern. A field it does not find is empty. Tried on a Catalyst 8000V (17.13) and an
  IOS XRv 9000 (7.11); other hardware may print these differently.
- ncclient accepts any host key from these platforms, whatever it is asked to check. The
  server therefore compares the key itself, before the login is sent.
- Without the router's model (`--models`), the IOS XE watchdog tells list entries apart by
  their first leaf.
- A list entry that the change made is removed whole only if the command line shows it as
  new. Otherwise only the settings the change wrote are removed, and an empty entry can stay.
- `get_config` returns the configuration as the router holds it, password hashes included.
