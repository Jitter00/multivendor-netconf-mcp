"""IOS XE: the change list, the list keys from the model, and the server's own rollback."""
import contextlib
import re

import pytest
from lxml import etree

from multivendor_netconf_mcp import cisco, core, diff, models, rollback

NATIVE = '<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">%s</native>'
BGP = NATIVE % ('<router><bgp xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-bgp"><id>65001</id>'
                "<neighbor><id>10.0.2.2</id><shutdown/></neighbor></bgp></router>")
DESC = NATIVE % ("<interface><GigabitEthernet><name>2</name><description>to xe2</description>"
                 "</GigabitEthernet></interface>")
USER = NATIVE % "<username><name>other</name><privilege>15</privilege></username>"
# Change lists as the server printed them on a Catalyst 8000V, IOS XE 17.13.
BGP_DIFF = "+ router bgp[65001] neighbor[10.0.2.2] shutdown"
DESC_DIFF = "+ interface GigabitEthernet[2] description = to xe2"
USER_DIFF = "+ username[other] name = other\n+ username[other] privilege = 15"


def reply(body):
    return ('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">' + NATIVE % body + "</data>")


RUNNING = reply(
    "<hostname>xe1</hostname>"
    "<username><name>holddown</name><privilege>15</privilege></username>"
    "<interface>"
    "<GigabitEthernet><name>1</name><description>management</description></GigabitEthernet>"
    "<GigabitEthernet><name>2</name></GigabitEthernet>"
    "<Loopback><name>0</name></Loopback>"
    "</interface>"
    '<router><bgp xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-bgp"><id>65001</id>'
    "<neighbor><id>10.0.2.2</id><remote-as>65002</remote-as></neighbor></bgp></router>")


@pytest.mark.parametrize("old,new,expected", [
    ("<GigabitEthernet><name>2</name></GigabitEthernet>",
     "<GigabitEthernet><name>2</name><description>to xe2</description></GigabitEthernet>",
     [DESC_DIFF]),
    ("<remote-as>65002</remote-as></neighbor>", "<remote-as>65002</remote-as><shutdown/></neighbor>",
     [BGP_DIFF]),
    ("<hostname>xe1</hostname>", "<hostname>other</hostname>", ["- hostname = xe1", "+ hostname = other"]),
    # An entry of a list with one entry is still named by its key.
    ("<username><name>holddown</name><privilege>15</privilege></username>", "",
     ["- username[holddown] name = holddown", "- username[holddown] privilege = 15"]),
    ("<Loopback><name>0</name></Loopback>",
     "<Loopback><name>0</name></Loopback><Loopback><name>5</name><shutdown/></Loopback>",
     ["+ interface Loopback[5] name = 5", "+ interface Loopback[5] shutdown"]),
    ("<description>management</description>", "<description>management</description>", []),
])
def test_the_servers_change_list(server, old, new, expected):
    assert old in RUNNING
    platform = core.PLATFORMS["iosxe"]
    assert diff.changes(RUNNING, RUNNING.replace(old, new), platform) == expected


ROUTE = ("<ip-route-interface-forwarding-list><prefix>10.77.0.0</prefix><mask>%s</mask>"
         "<fwd-list><fwd>Null0</fwd></fwd-list></ip-route-interface-forwarding-list>")


def routes(*masks):
    return reply("<ip><route>" + "".join(ROUTE % mask for mask in masks) + "</route></ip>")


@pytest.mark.parametrize("new", [("255.0.0.0", "255.255.0.0"), ("255.255.0.0", "255.0.0.0")])
def test_entries_that_share_their_first_leaf_are_not_taken_for_one(server, new):
    """A static route is keyed by prefix and mask. Told apart by the prefix alone, a second
    route to it would be compared with itself and the new one not seen."""
    platform = core.PLATFORMS["iosxe"]
    old = routes("255.255.0.0")
    where = "ip route ip-route-interface-forwarding-list[10.77.0.0]"
    lines = [f"+ {where} prefix = 10.77.0.0", f"+ {where} mask = 255.0.0.0",
             f"+ {where} fwd-list fwd = Null0"]
    assert diff.changes(old, routes(*new), platform) == lines
    assert diff.changes(routes(*new), old, platform) == [
        line.replace("+", "-", 1) for line in lines]
    assert diff.changes(routes(*new), routes(*reversed(new)), platform) == []


YANG = {
    "lab-native": """
        module lab-native {
          namespace "http://cisco.com/ns/yang/Cisco-IOS-XE-native"; prefix ios;
          import lab-types { prefix t; }
          container native {
            container banner { leaf name { type string; } leaf text { type string; } }
            container ip { container route {
              list ip-route-interface-forwarding-list {
                key "prefix mask";
                leaf prefix { type t:address; } leaf mask { type t:address; }
                list fwd-list { key fwd; leaf fwd { type string; } }
              }
              choice how { case one { list by-choice { key a; leaf a { type string; } } } }
            } }
            container router { }
            list seen { config false; key a; leaf a { type string; } }
          }
        }""",
    "lab-bgp": """
        module lab-bgp {
          namespace "http://cisco.com/ns/yang/Cisco-IOS-XE-bgp"; prefix bgp;
          import lab-native { prefix ios; }
          augment "/ios:native/ios:router" { list bgp {
            key id; leaf id { type string; }
            list neighbor { key id; leaf id { type string; } leaf remote-as { type string; } }
          } }
        }""",
    "lab-types": """
        module lab-types {
          namespace "urn:lab:types"; prefix t;
          typedef address { type string; }
        }""",
}
IOS, IOSBGP = (f"{{http://cisco.com/ns/yang/Cisco-IOS-XE-{name}}}" for name in ("native", "bgp"))


@pytest.fixture(scope="module")
def lists(server):
    return models.list_keys(YANG, re.compile(r"^lab-(?!types)"))


def test_list_keys_come_from_the_model(lists):
    route = f"/{IOS}native/{IOS}ip/{IOS}route"
    assert lists == {
        f"{route}/{IOS}ip-route-interface-forwarding-list": ["prefix", "mask"],
        f"{route}/{IOS}ip-route-interface-forwarding-list/{IOS}fwd-list": ["fwd"],
        f"{route}/{IOS}by-choice": ["a"],
        f"/{IOS}native/{IOS}router/{IOSBGP}bgp": ["id"],
        f"/{IOS}native/{IOS}router/{IOSBGP}bgp/{IOSBGP}neighbor": ["id"],
    }


def test_modules_that_cannot_be_read_are_an_error(server):
    with pytest.raises(ValueError):
        models.list_keys({"lab-native": YANG["lab-native"]}, re.compile("^lab-native"))


def test_with_the_model_an_entry_is_named_by_all_its_keys(server, lists):
    platform = core.PLATFORMS["iosxe"]
    where = "ip route ip-route-interface-forwarding-list"
    assert diff.changes(routes("255.255.0.0"), routes("255.0.0.0", "255.255.0.0"),
                          platform, lists) == [
        f"+ {where}[10.77.0.0,255.0.0.0] prefix = 10.77.0.0",
        f"+ {where}[10.77.0.0,255.0.0.0] mask = 255.0.0.0",
        f"+ {where}[10.77.0.0,255.0.0.0] fwd-list[Null0] fwd = Null0"]
    # One of two routes to a prefix changes: only what changed in it is listed.
    both = routes("255.0.0.0", "255.255.0.0")
    lines = diff.changes(both, both.replace("Null0", "Null1", 1), platform, lists)
    assert lines == [f"- {where}[10.77.0.0,255.0.0.0] fwd-list[Null0] fwd = Null0",
                     f"+ {where}[10.77.0.0,255.0.0.0] fwd-list[Null1] fwd = Null1"]
    # The lists the lab's tests know keep their names.
    assert diff.changes(RUNNING, RUNNING.replace(
        "<remote-as>65002</remote-as></neighbor>",
        "<remote-as>65002</remote-as><shutdown/></neighbor>"), platform, lists) == [BGP_DIFF]


def test_what_the_model_does_not_hold_is_still_named_by_its_first_leaf(server, lists):
    """A management interface without its name in the line would not be seen as one."""
    platform = core.PLATFORMS["iosxe"]
    old = "<GigabitEthernet><name>2</name></GigabitEthernet>"
    new = "<GigabitEthernet><name>2</name><description>to xe2</description></GigabitEthernet>"
    assert diff.changes(RUNNING, RUNNING.replace(old, new), platform, lists) == [DESC_DIFF]


def test_a_key_or_a_value_cannot_write_a_line_of_its_own(server):
    platform = core.PLATFORMS["iosxe"]
    hostile = ("<interface><GigabitEthernet><name>5] description = x</name><shutdown/>"
               "<description>a&#10;+ interface Loopback[0] description = b\\</description>"
               "</GigabitEthernet></interface>")
    lines = diff.changes(reply(""), reply(hostile), platform)
    assert lines == [
        "+ interface GigabitEthernet[5\\] description = x] name = 5] description = x",
        "+ interface GigabitEthernet[5\\] description = x] shutdown",
        "+ interface GigabitEthernet[5\\] description = x] description = "
        "a\\u000a+ interface Loopback[0] description = b\\\\"]


def test_a_change_has_to_be_written_in_the_model_that_is_compared(server):
    platform = core.PLATFORMS["iosxe"]
    for text in ('<interfaces xmlns="urn:ietf:params:xml:ns:yang:ietf-interfaces"/>', "not xml",
                 "<config/>", '<!DOCTYPE x [<!ENTITY a "b">]>' + DESC):
        with pytest.raises(ValueError):
            core.config_element(text, platform)
    assert len(core.config_element(DESC, platform)) == 1


# The server's own rollback: IOS XE 17.13 leaves an unconfirmed BGP change in place.

NS = "{http://cisco.com/ns/yang/Cisco-IOS-XE-native}"
OP = "{urn:ietf:params:xml:ns:netconf:base:1.0}operation"


IOSXE = core.PLATFORMS["iosxe"]


def cli(*lines):
    return rollback.cli_lines("\n".join(["hostname xe1", *lines, "end"]))


def undo(change, before, now, lists=None, cli_before=None, cli_now=None):
    known = {"before": before, "cli": cli_before,
             "change": etree.tostring(core.config_element(change, IOSXE)).decode()}
    config = rollback.undo_config(known, now, IOSXE, lists, cli_now)
    return None if config is None else [
        (path, element.get(OP), element.text) for path, element in flat(config[0])]


def flat(element, path=""):
    """Every element that is a leaf or carries an operation, with its path."""
    for child in element:
        here = f"{path}/{core.name(child)}"
        if child.get(OP) or not len(child):
            yield here, child
        if not child.get(OP):
            yield from flat(child, here)


def bgp(inside):
    return NATIVE % (f'<router><bgp xmlns="{IOSBGP[1:-1]}"><id>65001</id>{inside}</bgp></router>')


def test_undo_is_nothing_when_the_router_rolled_back_itself(server):
    assert undo(BGP, RUNNING, RUNNING) is None
    assert undo(DESC, RUNNING, RUNNING) is None


def test_undo_takes_back_only_the_leaf_the_change_wrote(server):
    """And never replaces a part with the copy, which can lack what the router has."""
    now = RUNNING.replace("<remote-as>65002</remote-as>",
                          "<remote-as>65002</remote-as><shutdown/>")
    where = "/router/bgp"
    assert undo(BGP, RUNNING, now) == [
        (f"{where}/id", None, "65001"), (f"{where}/neighbor/id", None, "10.0.2.2"),
        (f"{where}/neighbor/shutdown", "remove", None)]


def test_undo_leaves_a_neighbour_the_copy_does_not_hold(server):
    theirs = "<neighbor><id>10.9.9.9</id><remote-as>65009</remote-as></neighbor>"
    now = RUNNING.replace("<remote-as>65002</remote-as></neighbor>",
                          f"<remote-as>65002</remote-as><shutdown/></neighbor>{theirs}")
    assert "10.9.9.9" not in str(undo(BGP, RUNNING, now))


def test_undo_does_not_remove_a_bgp_process_the_copy_lacks(server):
    """A reading without any BGP configuration, as one on 17.13 was."""
    before = reply("<hostname>xe1</hostname>")
    new = "<neighbor><id>192.0.2.99</id><remote-as>65099</remote-as></neighbor>"
    old = "<neighbor><id>10.0.2.2</id><remote-as>65002</remote-as></neighbor>"
    had = cli("router bgp 65001", " neighbor 10.0.2.2 remote-as 65002")
    has = cli("router bgp 65001", " neighbor 10.0.2.2 remote-as 65002",
              " neighbor 192.0.2.99 remote-as 65099")
    for inside in (old + new, new):         # the reading now may lack the old one as well
        body = bgp(inside)
        now = reply(body[body.index(">") + 1:body.rindex("</native>")])
        assert undo(bgp(new), before, now, None, had, has) == [
            ("/router/bgp/id", None, "65001"), ("/router/bgp/neighbor", "remove", None)]


def test_undo_keeps_what_ios_moved_into_an_address_family(server):
    """17.13.1: the reading has no `network` before the change, the command line has."""
    def family(*networks):
        return ("<address-family><no-vrf><ipv4><af-name>unicast</af-name><ipv4-unicast><network>"
                + "".join(f"<with-mask><number>{n}</number><mask>255.255.255.128</mask>"
                          "</with-mask>" for n in networks)
                + "</network></ipv4-unicast></ipv4></no-vrf></address-family>")
    change = bgp(family("198.51.100.0"))
    now = RUNNING.replace("</bgp>", family("10.255.0.22", "198.51.100.0") + "</bgp>")
    keys = {f"/{IOS}native/{IOS}router/{IOSBGP}bgp": ["id"]}
    af = f"/{IOS}native/{IOS}router/{IOSBGP}bgp/{IOSBGP}address-family/{IOSBGP}no-vrf/{IOSBGP}ipv4"
    keys |= {af: ["af-name"],
             f"{af}/{IOSBGP}ipv4-unicast/{IOSBGP}network/{IOSBGP}with-mask": ["number", "mask"]}
    had = cli("router bgp 65001", " network 10.255.0.22 mask 255.255.255.128")
    has = cli("router bgp 65001", " address-family ipv4",
              "  network 10.255.0.22 mask 255.255.255.128",
              "  network 198.51.100.0 mask 255.255.255.128")
    removed = [line for line in undo(change, RUNNING, now, keys, had, has) if line[1]]
    assert [path.rsplit("/", 1)[1] for path, *_ in removed] == ["with-mask"]
    assert not rollback.cli_lost(had, has)          # moved is not lost


def test_undo_puts_back_a_changed_value_and_a_removed_entry(server):
    now = RUNNING.replace("<hostname>xe1</hostname>", "<hostname>other</hostname>")
    assert undo(NATIVE % "<hostname>other</hostname>", RUNNING, now) == [("/hostname", None, "xe1")]
    gone = "<neighbor><id>10.0.2.2</id><remote-as>65002</remote-as></neighbor>"
    change = bgp(f'<neighbor xmlns:nc="{core.BASE}" nc:operation="remove"><id>10.0.2.2</id>'
                 "</neighbor>")
    assert ("/router/bgp/neighbor/remote-as", None, "65002") in undo(
        change, RUNNING, RUNNING.replace(gone, ""))


def test_undo_puts_back_what_the_change_displaced_and_nothing_else(server):
    port = ("<interface><GigabitEthernet><name>2</name><ip><address>%s</address></ip>"
            "</GigabitEthernet></interface>")
    fixed = "<primary><address>10.0.0.1</address><mask>255.0.0.0</mask></primary>"
    before = reply("<hostname>xe1</hostname>" + port % fixed)
    where = "/interface/GigabitEthernet"
    # The address gave way to DHCP; somebody else took the hostname out meanwhile.
    assert undo(NATIVE % (port % "<dhcp/>"), before, reply(port % "<dhcp/>")) == [
        (f"{where}/name", None, "2"), (f"{where}/ip/address/dhcp", "remove", None),
        (f"{where}/ip/address/primary/address", None, "10.0.0.1"),
        (f"{where}/ip/address/primary/mask", None, "255.0.0.0")]
    # A "replace" of a neighbour that left its AS number out.
    change = bgp(f'<neighbor xmlns:nc="{core.BASE}" nc:operation="replace"><id>10.0.2.2</id>'
                 "<shutdown/></neighbor>")
    now = RUNNING.replace("<remote-as>65002</remote-as>", "<shutdown/>")
    assert undo(change, RUNNING, now)[2:] == [
        ("/router/bgp/neighbor/shutdown", "remove", None),
        ("/router/bgp/neighbor/remote-as", None, "65002")]


def test_undo_removes_a_new_entry_whole_with_what_the_router_added_to_it(server):
    change = NATIVE % "<interface><Loopback><name>99</name></Loopback></interface>"
    now = RUNNING.replace("</interface>", "<Loopback><name>99</name><logging><event/></logging>"
                          "</Loopback></interface>")
    assert undo(change, RUNNING, now, None, cli(), cli("interface Loopback99")) == [
        ("/interface/Loopback", "remove", None)]


def test_nothing_is_saved_when_the_command_line_lost_something(server):
    router = Router(RUNNING)
    known = {"cli": cli("router bgp 65001", " redistribute static")}
    note = rollback.check_and_save(router, known, cli("router bgp 65001"), IOSXE)
    assert "NOT SAVED" in note and "router bgp 65001 / redistribute static" in note
    assert "Not saved" in rollback.check_and_save(router, known, None, IOSXE)
    assert not router.sent
    assert rollback.check_and_save(router, known, known["cli"], IOSXE) == ""
    assert router.sent == ["dispatch"]
    assert rollback.cli_lines("% Invalid input") is None


def test_a_timed_commit_is_recorded_and_refuses_a_second(server, tmp_path, monkeypatch):
    monkeypatch.setenv("NETCONF_MCP_STATE", str(tmp_path))
    monkeypatch.setattr(rollback.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setitem(core.DEVICES, "xe1", {"platform": "iosxe"})
    config = core.config_element(BGP, core.PLATFORMS["iosxe"])
    token = rollback.arm("xe1", config, RUNNING, 60)
    record = rollback.record("xe1")
    assert "<router>" in record["change"] and record["before"] == RUNNING
    assert "unconfirmed change" in server.load_and_commit_config("xe1", BGP, dry_run=True)
    rollback.forget("xe1", "another-token")
    assert rollback.record("xe1") is not None
    rollback.forget("xe1", token)
    assert rollback.record("xe1") is None
    assert "no confirmed commit is pending" in server.confirm_commit("xe1")


# Taking a confirmed commit back before its timer.

BANNER = ('<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native"><banner><motd>hi'
          "</motd></banner></native>")


class Router:
    """A router that is told to cancel a confirmed commit, and holds `running` after."""
    def __init__(self, running):
        self.running, self.sent = running, []

    def get_config(self, source, filter=None):
        return type("Reply", (), {"data_xml": self.running})

    def locked(self, target):
        return contextlib.nullcontext()

    def cancel_commit(self, persist_id):
        self.sent.append(("cancel_commit", persist_id))

    def __getattr__(self, name):
        return lambda *args, **named: self.sent.append(name)


def armed(server, monkeypatch, tmp_path, platform, router):
    monkeypatch.setenv("NETCONF_MCP_STATE", str(tmp_path))
    monkeypatch.setattr(rollback.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setitem(core.DEVICES, "r1", {"platform": platform})
    monkeypatch.setattr(core, "netconf", lambda name, timeout=60: contextlib.nullcontext(router))
    monkeypatch.setattr(models, "lists", lambda session, name: None)
    monkeypatch.setattr(cisco, "cli_config", lambda name: cli())


def test_a_confirmed_commit_is_cancelled_and_what_is_left_of_it_put_back(server, tmp_path,
                                                                         monkeypatch):
    left = RUNNING.replace("<interface>", "<banner><motd>hi</motd></banner><interface>")
    for now, restores in ((RUNNING, False), (left, True)):
        router = Router(now)
        armed(server, monkeypatch, tmp_path, "iosxe", router)
        assert "no confirmed commit is pending" in server.rollback_commit("r1")
        rollback.arm("r1", core.config_element(BANNER, core.PLATFORMS["iosxe"]), RUNNING, 60,
                     cli=cli())
        assert server.rollback_commit("r1").startswith("Rolled back on r1")
        assert router.sent[0] == ("cancel_commit", core.PERSIST)
        # 17.13 leaves some changes in place: those are put back, committed and saved.
        assert ("edit_config" in router.sent, "commit" in router.sent) == (restores, restores)
        assert rollback.record("r1") is None


def test_on_ios_xr_the_router_rolls_back_to_the_pending_commit_by_its_id(server, tmp_path,
                                                                         monkeypatch):
    """IOS XR answers ok to a cancel-commit and leaves the commit pending."""
    listing = ("SNo. Label/ID    User  Line  Client  Time Stamp\n~~~~ ~~~~\n"
               "1    1000000120  lab   netconf  YANG Frame  Thu Dec 10 09:15:59 2026\n")
    calls = []

    class Xr(Router):
        def dispatch(self, call):
            calls.append(etree.tostring(call).decode())

    router = Xr(RUNNING)
    armed(server, monkeypatch, tmp_path, "iosxr", router)
    monkeypatch.setattr(cisco, "command", lambda name, text: listing)
    monkeypatch.setattr(cisco, "_pending", lambda session: False)
    assert "no confirmed commit is pending" in server.rollback_commit("r1")
    assert not calls and not router.sent
    answers = iter([True, False, True, True])           # pending, then gone; then it stays
    monkeypatch.setattr(cisco, "_pending", lambda session: next(answers))
    assert server.rollback_commit("r1", "not what was meant").startswith("Rolled back on r1")
    assert "roll-back-configuration-to" in calls[0] and "cancel" not in str(router.sent)
    assert ">1000000120</" in calls[0] and ">not what was meant</" in calls[0]
    assert "still pending" in server.rollback_commit("r1")
    monkeypatch.setattr(cisco, "_pending", lambda session: True)
    monkeypatch.setattr(cisco, "command", lambda name, text: "Error on r1: no answer")
    assert "could not be read" in server.rollback_commit("r1")
    assert len(calls) == 2


class Shared:
    """A router whose candidate holds `candidate`, and whose running configuration is
    RUNNING. What else it is told is kept in `sent`."""
    def __init__(self, candidate):
        self.candidate, self.sent = candidate, []

    def get_config(self, source, filter=None):
        return type("Reply", (), {"data_xml": self.candidate if source == "candidate"
                                  else RUNNING})

    def locked(self, target):
        return contextlib.nullcontext()

    def __getattr__(self, name):
        return lambda *args, **named: self.sent.append(name)


def shared(monkeypatch, tmp_path, candidate):
    router = Shared(candidate)
    monkeypatch.setenv("NETCONF_MCP_STATE", str(tmp_path))
    monkeypatch.setitem(core.DEVICES, "r1", {"platform": "iosxe"})
    monkeypatch.setattr(core, "netconf", lambda name, timeout=60: contextlib.nullcontext(router))
    monkeypatch.setattr(models, "lists", lambda session, name: None)
    return router


def test_somebody_elses_work_in_the_candidate_is_left_alone(server, tmp_path, monkeypatch):
    router = shared(monkeypatch, tmp_path,
                    RUNNING.replace("<hostname>xe1</hostname>", "<hostname>theirs</hostname>"))
    for dry_run in (True, False):
        reply = server.load_and_commit_config("r1", BGP, dry_run=dry_run)
        assert "uncommitted changes that are not this server's" in reply
    # Nothing was loaded, discarded or committed.
    assert not {"edit_config", "discard_changes", "commit"} & set(router.sent)


def test_an_empty_candidate_is_used_as_before(server, tmp_path, monkeypatch):
    router = shared(monkeypatch, tmp_path, RUNNING)
    reply = server.load_and_commit_config("r1", BGP, dry_run=True)
    assert reply.startswith("Dry run: validated by r1")
    assert "edit_config" in router.sent and "discard_changes" in router.sent
