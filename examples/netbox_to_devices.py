"""Write the server's devices.json from NetBox.

    NETBOX_URL=https://netbox.example.com NETBOX_TOKEN=... \
        python examples/netbox_to_devices.py --login login.json -o devices.json --filter tag=mcp

Every device NetBox returns for the filters becomes an entry: its name, its primary IPv4
address (else IPv6, else out-of-band), and its platform, mapped to the server's platform
names. The login comes from the --login file, not from NetBox:

    {"username": "netconf", "password_env": "ROUTER_PASSWORD"}

with, optionally, per device: {"username": ..., "devices": {"xe1": {"username": ...}}}.
Use password_env or key_file there, so that devices.json holds no password.

The file is written only when it changes, in one step, so the server never reads half of
it; it re-reads the file at its next call. Run this on a timer or from a NetBox webhook.
A device without an address or with a platform not in the map is left out, and said so on
standard error. Needs Python 3.11 and nothing else.
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

# NetBox platform slug: the server's platform. --platform adds to it or changes it.
PLATFORMS = {
    "junos": "junos", "juniper-junos": "junos",
    "eos": "eos", "arista-eos": "eos",
    "ios-xe": "iosxe", "iosxe": "iosxe", "cisco-ios-xe": "iosxe",
    "ios-xr": "iosxr", "iosxr": "iosxr", "cisco-ios-xr": "iosxr",
}


def fetch(url, token, filters):
    """Every device for the filters, page by page."""
    # NetBox 4.5 tokens (nbt_...) are sent as Bearer; older ones as Token.
    scheme = "Bearer" if token.startswith("nbt_") else "Token"
    query = [*filters, ("limit", "200"),
             ("fields", "name,platform,primary_ip4,primary_ip6,oob_ip")]
    page = f"{url.rstrip('/')}/api/dcim/devices/?{urllib.parse.urlencode(query)}"
    devices = []
    while page:
        request = urllib.request.Request(page, headers={
            "Authorization": f"{scheme} {token}", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as reply:
            body = json.load(reply)
        devices += body["results"]
        page = body.get("next")
    return devices


def address(device):
    for field in ("primary_ip4", "primary_ip6", "oob_ip"):
        found = device.get(field) or {}
        if found.get("address"):
            return found["address"].split("/")[0]
    return None


def entries(devices, platforms, login):
    """{name: entry} and the reasons the others were left out."""
    defaults = {key: value for key, value in login.items() if key != "devices"}
    own = login.get("devices", {})
    out, skipped = {}, []
    for device in devices:
        name = device.get("name")
        slug = (device.get("platform") or {}).get("slug")
        host = address(device)
        if not name:
            skipped.append("a device without a name")
        elif slug not in platforms:
            skipped.append(f"{name}: platform {slug!r} is not in the map")
        elif not host:
            skipped.append(f"{name}: no primary or out-of-band address")
        else:
            out[name] = {"host": host, "platform": platforms[slug],
                         **defaults, **own.get(name, {})}
    return out, skipped


def write(path, devices):
    """Write the file if it changed, in one step. True when it was written."""
    text = json.dumps(devices, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text() == text:
        return False
    part = path.with_name(f".{path.name}.part")
    part.write_text(text)
    part.chmod(0o600)
    os.replace(part, path)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-o", "--output", required=True, type=Path, help="devices.json to write")
    parser.add_argument("--login", required=True, type=Path,
                        help="JSON file with the login fields, as in the docstring")
    parser.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE",
                        help="a NetBox device filter, for example tag=mcp or site=lon1")
    parser.add_argument("--platform", action="append", default=[], metavar="SLUG=PLATFORM",
                        help="map a NetBox platform slug to junos, iosxe, iosxr or eos")
    options = parser.parse_args(argv)
    url, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        sys.exit("NETBOX_URL and NETBOX_TOKEN have to be set")
    platforms = dict(PLATFORMS)
    for pair in options.platform:
        slug, _, platform = pair.partition("=")
        platforms[slug] = platform
    filters = [tuple(pair.split("=", 1)) for pair in options.filter]
    login = json.loads(options.login.read_text())
    devices, skipped = entries(fetch(url, token, filters), platforms, login)
    for reason in skipped:
        print(f"left out: {reason}", file=sys.stderr)
    changed = write(options.output, devices)
    print(f"{len(devices)} devices; {options.output} "
          f"{'written' if changed else 'unchanged'}", file=sys.stderr)


if __name__ == "__main__":
    main()
