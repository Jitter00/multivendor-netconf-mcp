# Juniper Junos

`"platform": "junos"` in `devices.json`. The routers need `set system services netconf ssh`.

## How Junos behaved

Found on vSRX, Junos 20.4R3:

- **The rollback was a little late.** A 1-minute timer restored the configuration 64
  seconds after the commit.
- **The router does not give its comparison as XML.** `get-configuration` with
  `compare="rollback"` returned the text diff for `format="xml"` and `format="json"` alike.
  That is why the server compares the two configurations itself.
- **Most pipes are dropped without a word.** `show bgp summary | match Establ` returned the
  whole summary, and so did `count`, `except`, `find`, `last`, `trim` and `no-more`.
  `| display set` and `| compare rollback 1` on `show configuration` did what they say.
  The server therefore refuses every pipe and filters the output itself; `get_config` has
  `format` and `compare_rollback` for the two that worked.
- **Nothing in the commit history marks a pending confirmed commit** on this release. It is
  told by its comment ("commit confirmed, rollback in ..."), which holds only because
  confirming or rolling back adds a history entry.
- **The hello message names no YANG modules.** The table of list keys is filed under the
  list of modules the router serves.
- **`get-schema` answers in an element of Junos's own**, which ncclient does not read; the
  server reads the reply itself.
- **Validation errors come without a tag or a path**, as text: "Referenced filter 'NOPE'
  is not defined".

## Limits

- Tried on one release, on virtual routers, with key login only.
- The two lab routers were clones and showed the same host key.
- `groups` and `apply-groups` are compared as they are written. What a group changes
  where it is applied does not show under the places it applies to.
- `compare_rollback` compares the whole configuration: a filter is not applied to it.
  A confirm is itself a commit, so right after one, rollback 1 shows no difference and
  rollback 2 is the configuration before the change.
- A command's `xml` and `json` output is filtered by line like any other.
