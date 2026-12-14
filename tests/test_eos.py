"""Arista EOS: the change list in the OpenConfig models, and the timer in the scheduler."""
import pytest
from lxml import etree

from multivendor_netconf_mcp import core, diff, eos, models, rollback

IF = "http://openconfig.net/yang/interfaces"
NI = "http://openconfig.net/yang/network-instance"
EOS = core.PLATFORMS["eos"]
DESC = (f'<interfaces xmlns="{IF}"><interface><name>Ethernet1</name><config>'
        "<description>to eos2</description></config></interface></interfaces>")
NEIGHBOUR = ("<neighbor><neighbor-address>10.0.12.%d</neighbor-address><config>"
             "<neighbor-address>10.0.12.%d</neighbor-address><peer-as>65002</peer-as></config>"
             "</neighbor>")


def reply(interface="", neighbours=NEIGHBOUR % (2, 2)):
    return ('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">'
            f'<interfaces xmlns="{IF}"><interface><name>Ethernet1</name><config>'
            f"<name>Ethernet1</name>{interface}</config></interface></interfaces>"
            f'<network-instances xmlns="{NI}"><network-instance><name>default</name>'
            "<protocols><protocol><identifier>BGP</identifier><name>BGP</name><bgp>"
            f"<neighbors>{neighbours}</neighbors></bgp></protocol></protocols>"
            "</network-instance></network-instances>"
            '<arista xmlns="http://arista.com/yang/experimental/eos"><eos/></arista></data>')


# Change lists as the server printed them on cEOS-lab 4.35.0F.
def test_the_servers_change_list():
    lists = {f"/{{{NI}}}network-instances/{{{NI}}}network-instance/{{{NI}}}protocols"
             f"/{{{NI}}}protocol": ["identifier", "name"]}
    new = reply("<description>to eos2</description>", NEIGHBOUR % (2, 2) + NEIGHBOUR % (3, 3))
    bgp = "network-instances network-instance[default] protocols protocol[BGP,BGP] bgp"
    assert diff.changes(reply(), new, EOS, lists) == [
        "+ interfaces interface[Ethernet1] config description = to eos2",
        f"+ {bgp} neighbors neighbor[10.0.12.3] neighbor-address = 10.0.12.3",
        # <config> repeats the entry's key as its first leaf and is not an entry itself.
        f"+ {bgp} neighbors neighbor[10.0.12.3] config neighbor-address = 10.0.12.3",
        f"+ {bgp} neighbors neighbor[10.0.12.3] config peer-as = 65002"]


def test_entries_in_another_order_are_no_change():
    one, other = NEIGHBOUR % (2, 2), NEIGHBOUR % (3, 3)
    assert diff.changes(reply(neighbours=one + other), reply(neighbours=other + one), EOS) == []


def test_a_change_has_to_be_written_in_the_openconfig_models():
    assert len(core.config_element(DESC, EOS)) == 1
    for other in ('<arista xmlns="http://arista.com/yang/experimental/eos"/>',
                  '<commands xmlns="http://arista.com/yang/rpc/netconf"><command>reload'
                  "</command></commands>"):
        with pytest.raises(ValueError, match="an OpenConfig model"):
            core.config_element(f"<config>{DESC}{other}</config>", EOS)


def test_modules_are_followed_when_their_names_are_quoted():
    assert models.NEEDS.findall('  import "ietf-netconf" {\n include openconfig-a;\n'
                                " import 'b' { prefix b; }") == ["ietf-netconf",
                                                                 "openconfig-a", "b"]


def test_the_job_is_set_on_the_switchs_own_clock(monkeypatch):
    monkeypatch.setattr(eos, "command", lambda router, command: (
        "Thu Dec 31 23:59:50 2026\nTimezone: Asia/Kolkata\nClock source: local"))
    copy, job = eos.job("eos1", 20)
    assert copy == "copy running-config flash:netconf-mcp-rollback.cfg"
    assert job == ("schedule netconf-mcp-rollback at 00:00:10 01/01/2027 interval 1440 "
                   "timeout 5 max-log-files 1 command configure replace "
                   "flash:netconf-mcp-rollback.cfg")
    monkeypatch.setattr(eos, "command", lambda router, command: "Error on eos1: no")
    with pytest.raises(ValueError, match="clock could not be read"):
        eos.job("eos1", 20)


class Session:
    """A switch that applies what it is given, except what `ignores` names."""
    connected = True

    def __init__(self, ignores=""):
        self.running = self.candidate = reply()
        self.sent, self.ignores = [], ignores
        self.server_capabilities = ["urn:x?module=openconfig-interfaces"]

    def get_config(self, source, filter=None):
        return type("Reply", (), {"data_xml": getattr(self, source)})

    def edit_config(self, target, config):
        self.sent.append("edit")
        self.candidate = reply("<description>to eos2</description><mtu>9000</mtu>")

    def dispatch(self, rpc):
        self.sent.append([line.text for line in rpc.iter(f"{{{core.EOS_RPC}}}command")])

    def commit(self, **named):
        assert not named                        # never a confirmed commit: EOS ignores it
        self.sent.append("commit")
        self.running = self.candidate.replace(self.ignores, "")

    def __getattr__(self, name):
        return lambda *args, **named: self.sent.append(name)


@pytest.fixture
def switch(server, tmp_path, monkeypatch):
    monkeypatch.setenv("NETCONF_MCP_STATE", str(tmp_path))
    monkeypatch.setattr(rollback.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setitem(core.DEVICES, "eos1", {"platform": "eos"})
    monkeypatch.setattr(eos, "command", lambda router, command: "Sat Dec  5 15:29:06 2026")
    session = Session()
    monkeypatch.setattr(core, "netconf", lambda router, timeout=60: _Open(session))
    return session


class _Open:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *error):
        return False


def test_a_dry_run_commits_nothing(server, switch):
    out = server.load_and_commit_config("eos1", DESC, dry_run=True, confirm_timeout_secs=60)
    assert out.startswith("Dry run: accepted by eos1.")
    assert "+ interfaces interface[Ethernet1] config description = to eos2" in out
    assert "commit" not in switch.sent and rollback.record("eos1") is None
    assert not [sent for sent in switch.sent if isinstance(sent, list)]


def test_a_timed_commit_leaves_a_job_on_the_switch_and_confirming_takes_it_out(server, switch):
    assert "shortest timer" in server.load_and_commit_config("eos1", DESC,
                                                             confirm_timeout_secs=5)
    out = server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    assert "restores the previous configuration by itself in 60 seconds" in out
    copy, job = switch.sent[switch.sent.index("commit") - 1]
    assert copy.startswith("copy running-config flash:") and " at 15:30:06 12/05/2026 " in job
    assert "copy_config" not in switch.sent                 # not saved until confirmed
    record = rollback.record("eos1")
    assert record["touched"] == [[f"{{{IF}}}interfaces", f"{{{IF}}}interface"]]
    assert "unconfirmed change" in server.load_and_commit_config("eos1", DESC, dry_run=True)
    assert server.confirm_commit("eos1") == "Commit confirmed on eos1."
    assert ["no schedule netconf-mcp-rollback"] in switch.sent and rollback.record("eos1") is None
    assert "no confirmed commit is pending" in server.confirm_commit("eos1")


def test_a_confirm_after_the_switch_rolled_back_is_refused(server, switch):
    server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    switch.running = switch.candidate = reply()
    assert "has restored the previous configuration" in server.confirm_commit("eos1")


def test_a_change_that_changed_nothing_can_be_confirmed(server, switch):
    """It was answered with "no confirmed commit is pending": the running configuration
    was the one from before, which was taken for the job having run."""
    switch.running = reply("<description>to eos2</description><mtu>9000</mtu>")
    out = server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    assert out.startswith("Configuration committed on eos1.")
    assert rollback.record("eos1")["lines"] == []
    assert server.confirm_commit("eos1") == "Commit confirmed on eos1."
    assert rollback.record("eos1") is None


def test_a_confirm_looks_for_the_change_and_not_for_any_difference(server, switch):
    """After the switch rolled back, something the change never touched may differ."""
    server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    switch.running = switch.candidate = reply(neighbours=NEIGHBOUR % (3, 3))
    assert "has restored the previous configuration" in server.confirm_commit("eos1")


def test_what_the_switch_did_not_apply_is_said(server, switch):
    switch.ignores = "<mtu>9000</mtu>"
    out = server.load_and_commit_config("eos1", DESC)
    changes, left = out.split("\nNot applied, although the switch answered ok:\n")
    assert changes.endswith("+ interfaces interface[Ethernet1] config description = to eos2")
    assert left == "+ interfaces interface[Ethernet1] config mtu = 9000"


def test_the_watchdog_tells_a_restored_configuration_in_any_order():
    one, other = NEIGHBOUR % (2, 2), NEIGHBOUR % (3, 3)
    before, now = reply(neighbours=one + other), reply(neighbours=other + one)
    assert EOS["restore_commands"] and not diff.changes(before, now, EOS)


def test_the_watchdog_looks_for_the_change_and_not_for_any_difference():
    """After its own rollback a cEOS-lab 4.35.0F switch had lost an empty container that
    the change never touched. The watchdog took that for the change, restored eight times
    and gave up."""
    before, changed = reply(), reply("<description>to eos2</description>")
    known = {"before": before, "lines": diff.changes(before, changed, EOS)}
    assert known["lines"] == ["+ interfaces interface[Ethernet1] config description = to eos2"]
    assert rollback.still_there(known, changed, EOS) == known["lines"]
    derived = reply("<mtu>9000</mtu>")          # differs from before, but not by the change
    assert diff.changes(before, derived, EOS) and not rollback.still_there(known, derived, EOS)
    both = reply("<description>to eos2</description><mtu>9000</mtu>")
    assert rollback.still_there(known, both, EOS) == known["lines"]
    # A record from 0.4.0 holds no lines: every difference counts, as it did.
    assert rollback.still_there({"before": before}, derived, EOS)


def test_restore_names_each_part_under_its_own_top():
    touched = [[f"{{{IF}}}interfaces", f"{{{IF}}}interface"],
               [f"{{{NI}}}network-instances", f"{{{NI}}}network-instance"]]
    now = reply("<description>to eos2</description>", NEIGHBOUR % (3, 3))
    config = rollback.restore_config(reply(), now, touched, EOS)
    assert [etree.QName(top).localname for top in config] == ["interfaces", "network-instances"]
    assert rollback.restore_config(reply(), reply(), touched, EOS) is None


def restoring(switch):
    """Have the switch put its copy back when it is given the lines that load it."""
    plain = switch.dispatch

    def dispatch(rpc):
        plain(rpc)
        if switch.sent[-1] == list(EOS["restore_commands"]):
            switch.candidate = reply()
    switch.dispatch = dispatch


def test_a_timed_commit_is_taken_back_by_loading_the_copy(server, switch):
    assert "no confirmed commit is pending" in server.rollback_commit("eos1")
    server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    restoring(switch)
    assert server.rollback_commit("eos1").startswith("Rolled back on eos1")
    assert list(EOS["restore_commands"]) in switch.sent and switch.running == reply()
    assert rollback.record("eos1") is None      # the watchdog has nothing left to do
    assert "no confirmed commit is pending" in server.rollback_commit("eos1")


def test_a_switch_that_keeps_the_change_is_left_to_its_job_and_the_watchdog(server, switch):
    server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    out = server.rollback_commit("eos1")
    assert out.startswith("Error on eos1: the switch answered ok and still holds")
    assert "+ interfaces interface[Ethernet1] config description = to eos2" in out
    assert rollback.record("eos1") is not None


def test_a_confirm_is_refused_when_somebody_else_configured_during_the_timer(server, switch):
    server.load_and_commit_config("eos1", DESC, confirm_timeout_secs=60)
    assert "after" in rollback.record("eos1")
    # Somebody sets an MTU on another port on the command line, during the timer.
    switch.running = switch.running.replace("</interfaces>", (
        "<interface><name>Ethernet9</name><config><name>Ethernet9</name><mtu>1400</mtu>"
        "</config></interface></interfaces>"))
    out = server.confirm_commit("eos1")
    assert out.startswith("Error on eos1: not confirmed.")
    assert "Ethernet9" in out and "mtu = 1400" in out
    # The job is still on the switch: nothing was taken out or saved.
    assert ["no schedule netconf-mcp-rollback"] not in switch.sent
    assert rollback.record("eos1") is not None
