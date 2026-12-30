"""IOS XE: the change list, the list keys from the model, and the rollback."""
import contextlib
import re

import pytest
from lxml import etree
from ncclient.operations import RPCError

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


# Taking a confirmed commit back before its timer.

class Router:
    """A router that holds `running`, and `cancelled` once a confirmed commit is cancelled."""
    def __init__(self, running, cancelled=None):
        self.running, self.cancelled, self.sent = running, cancelled, []

    def get_config(self, source, filter=None):
        return type("Reply", (), {"data_xml": self.running})

    def locked(self, target):
        return contextlib.nullcontext()

    def cancel_commit(self, persist_id):
        self.sent.append(("cancel_commit", persist_id))
        if self.cancelled is None:              # as 26.02.01 and 17.13 answer
            raise RPCError(etree.fromstring(
                '<rpc-error xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">'
                "<error-type>application</error-type><error-tag>invalid-value</error-tag>"
                "<error-severity>error</error-severity>"
                "<error-message>incorrect persist-id</error-message></rpc-error>"))
        self.running = self.cancelled

    def __getattr__(self, name):
        return lambda *args, **named: self.sent.append(name)


def reach(monkeypatch, tmp_path, platform, router):
    monkeypatch.setenv("NETCONF_MCP_STATE", str(tmp_path))
    monkeypatch.setitem(core.DEVICES, "r1", {"platform": platform})
    monkeypatch.setattr(core, "netconf", lambda name, timeout=60: contextlib.nullcontext(router))
    monkeypatch.setattr(models, "lists", lambda session, name: None)


CHANGED = RUNNING.replace("<remote-as>65002</remote-as>",
                          "<remote-as>65002</remote-as><shutdown/>")


def test_a_pending_commit_is_cancelled_by_the_router(server, tmp_path, monkeypatch):
    router = Router(CHANGED, RUNNING)
    reach(monkeypatch, tmp_path, "iosxe", router)
    assert server.rollback_commit("r1").startswith("Rolled back on r1")
    assert router.sent == [("cancel_commit", core.PERSIST)]


def test_a_cancel_that_changes_nothing_is_not_called_a_rollback(server, tmp_path, monkeypatch):
    """17.13 answers ok to the cancel of a BGP change and keeps the change."""
    reach(monkeypatch, tmp_path, "iosxe", Router(CHANGED, CHANGED))
    reply = server.rollback_commit("r1")
    assert reply.startswith("Error on r1") and "may still be in place" in reply


def test_a_cancel_the_router_refuses_is_an_error(server, tmp_path, monkeypatch):
    reach(monkeypatch, tmp_path, "iosxe", Router(RUNNING))
    reply = server.rollback_commit("r1")
    assert reply.startswith("Error on r1") and "incorrect persist-id" in reply


def test_a_timed_commit_on_ios_xe_is_left_to_the_router(server, tmp_path, monkeypatch):
    router = shared(monkeypatch, tmp_path, RUNNING)
    monkeypatch.setattr(rollback.subprocess, "Popen", lambda *a, **k: pytest.fail("a watchdog"))
    assert "restores the previous configuration by itself" in server.load_and_commit_config(
        "r1", BGP, confirm_timeout_secs=60)
    assert "commit" in router.sent and rollback.record("r1") is None
    # Confirmed by the persist id alone, and saved.
    router.sent.clear()
    assert server.confirm_commit("r1") == "Commit confirmed on r1."
    assert router.sent == ["commit", "dispatch"]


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
    reach(monkeypatch, tmp_path, "iosxr", router)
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
