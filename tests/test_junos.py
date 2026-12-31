"""Junos: the change list and what the server asks of the router."""
import contextlib
import re

import pytest
from lxml import etree

from multivendor_netconf_mcp import core, diff, junos, models

XNM = "http://xml.juniper.net/xnm/1.1/xnm"


def reply(body):
    return ('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" '
            'xmlns:junos="http://xml.juniper.net/junos/20.4R0/junos">'
            f'<configuration xmlns="{XNM}" junos:changed-seconds="1">{body}</configuration>'
            "</data>")


RUNNING = ("<system><host-name>vsrx2</host-name><services><ssh>\n</ssh></services></system>"
           "<interfaces><interface><name>ge-0/0/0</name><description>to-vsrx1</description>"
           "<unit><name>0</name><family><inet><address><name>10.0.1.2/30</name></address>"
           "</inet></family></unit></interface></interfaces>")


@pytest.mark.parametrize("old,new,expected", [
    ("<description>to-vsrx1</description>", "<description>x</description>",
     ["- interfaces interface[ge-0/0/0] description = to-vsrx1",
      "+ interfaces interface[ge-0/0/0] description = x"]),
    # host-name is not a key: `system` is one container.
    ("<ssh>\n</ssh>", "<ssh>\n</ssh><telnet/>", ["+ system services telnet"]),
    # deactivate: on a list entry, on a container and on a leaf.
    ("<address><name>10.0.1.2/30</name>", '<address inactive="inactive"><name>10.0.1.2/30</name>',
     ["+ interfaces interface[ge-0/0/0] unit[0] family inet address[10.0.1.2/30] inactive"]),
    ("<ssh>\n</ssh>", '<ssh inactive="inactive">\n</ssh>', ["+ system services ssh inactive"]),
    ("<description>to-vsrx1</description>",
     '<description inactive="inactive">to-vsrx1</description>',
     ["- interfaces interface[ge-0/0/0] description = to-vsrx1",
      "+ interfaces interface[ge-0/0/0] description = to-vsrx1 (inactive)"]),
    ("<host-name>vsrx2</host-name>", "<host-name>vsrx2</host-name>", []),
])
def test_the_change_list(server, old, new, expected):
    assert old in RUNNING
    platform = core.PLATFORMS["junos"]
    assert diff.changes(reply(RUNNING), reply(RUNNING.replace(old, new)), platform) == expected


YANG = {
    "junos-conf-root": """
        module junos-conf-root {
          namespace "http://yang.juniper.net/junos/conf/root"; prefix jc;
          container configuration { }
        }""",
    "junos-conf-security": """
        module junos-conf-security {
          namespace "http://yang.juniper.net/junos/conf/security"; prefix jc-security;
          import junos-conf-root { prefix jc; }
          augment "/jc:configuration" { container security { container policies {
            list policy { key "from-zone-name to-zone-name";
              leaf from-zone-name { type string; } leaf to-zone-name { type string; }
              list policy { key name; leaf name { type string; } }
            } } } }
        }""",
}


def test_the_models_paths_are_kept_by_name_and_used(server):
    platform = core.PLATFORMS["junos"]
    lists = models.list_keys(YANG, platform["models"], local=True)
    assert lists == {
        "/configuration/security/policies/policy": ["from-zone-name", "to-zone-name"],
        "/configuration/security/policies/policy/policy": ["name"]}
    pair = ("<policy><from-zone-name>trust</from-zone-name><to-zone-name>%s</to-zone-name>"
            "<policy><name>p</name></policy></policy>")
    old = reply("<security><policies>" + pair % "untrust" + "</policies></security>")
    new = reply("<security><policies>" + pair % "dmz" + pair % "untrust"
                + "</policies></security>")
    where = "security policies policy[trust,dmz]"
    assert diff.changes(old, new, platform, lists) == [
        f"+ {where} from-zone-name = trust", f"+ {where} to-zone-name = dmz",
        f"+ {where} policy[p] name = p"]


class Session:
    """Stands in for an ncclient session: records what is sent, answers from a table."""
    def __init__(self, answers=()):
        self.sent, self.answers = [], dict(answers)

    def dispatch(self, element):
        self.sent.append(etree.tostring(element).decode())
        name = etree.QName(element).localname
        return type("Reply", (), {"xml": self.answers.get(name, "<rpc-reply><ok/></rpc-reply>")})

    def edit_config(self, target, config):
        self.sent.append(etree.tostring(config).decode())


HISTORY = ("<rpc-reply><commit-information><commit-history><sequence-number>0"
           "</sequence-number>%s</commit-history><commit-history><sequence-number>1"
           "</sequence-number><comment>commit confirmed, rollback in 5mins</comment>"
           "</commit-history></commit-information></rpc-reply>")


VERSION = ("<rpc-reply><software-information><host-name>vsrx1</host-name>"
           "<junos-version>%s</junos-version></software-information></rpc-reply>")
COMMENT = "<comment>commit confirmed, rollback in 2mins</comment>"


@pytest.mark.parametrize("latest,entry,version,pending", [
    ("<commit-confirmed>rollback pending</commit-confirmed>", {}, "23.4R1.9", True),
    ("<log>a comment</log>", {}, "20.4R3.8", False),
    # Releases without the marker are told by the comment; the release says which they are.
    (COMMENT, {}, "20.4R3.8", True),
    (COMMENT, {}, "19.4R1", True),
    (COMMENT, {}, "21.1R1", False),
    (COMMENT, {}, "23.4R1.9", False),
    ("<log>commit confirmed, rollback in 2mins</log>", {}, "20.4R3.8", False),
    # The device list decides in place of the release, either way.
    (COMMENT, {"legacy_pending": True}, "23.4R1.9", True),
    (COMMENT, {"legacy_pending": False}, "20.4R3.8", False),
])
def test_a_pending_confirmed_commit_is_told_from_the_latest_entry(server, latest, entry,
                                                                  version, pending):
    session = Session({"get-commit-information": HISTORY % latest,
                       "get-software-information": VERSION % version})
    assert junos.pending(session, entry) is pending


def test_a_release_that_is_not_told_has_nothing_pending_by_its_comment(server):
    session = Session({"get-commit-information": HISTORY % COMMENT,
                       "get-software-information": "<rpc-reply><software-information/>"
                                                   "</rpc-reply>"})
    assert junos.pending(session, {}) is False


def test_the_release_is_asked_for_only_when_the_comment_is_all_there_is(server):
    marked = Session({"get-commit-information":
                      HISTORY % "<commit-confirmed>rollback pending</commit-confirmed>"})
    plain = Session({"get-commit-information": HISTORY % "<log>a comment</log>"})
    listed = Session({"get-commit-information": HISTORY % COMMENT})
    assert junos.pending(marked, {}) and not junos.pending(plain, {})
    assert junos.pending(listed, {"legacy_pending": True})
    assert not any("get-software-information" in sent
                   for session in (marked, plain, listed) for sent in session.sent)


def test_a_change_is_loaded_as_xml_or_as_set_lines(server):
    platform = core.PLATFORMS["junos"]
    session = Session()
    junos.load(session, "<configuration><system><services><telnet/></services>"
                                "</system></configuration>", platform)
    sent = etree.fromstring(session.sent[0])
    assert [element.tag for element in sent.iter()][1:] == [
        f"{{{XNM}}}{name}" for name in ("configuration", "system", "services", "telnet")]
    junos.load(session, 'set interfaces ge-0/0/0 description "a <b>"', platform)
    assert session.sent[1] == ('<load-configuration action="set" format="text">'
                               '<configuration-set>set interfaces ge-0/0/0 description '
                               '"a &lt;b&gt;"</configuration-set></load-configuration>')
    with pytest.raises(ValueError):
        junos.load(session, "<interfaces/>", platform)
    refusing = Session({"load-configuration": (
        "<rpc-reply><load-configuration-results><rpc-error><error-severity>error"
        "</error-severity><error-message>syntax error</error-message><bad-element>bogus"
        "</bad-element></rpc-error></load-configuration-results></rpc-reply>")})
    with pytest.raises(ValueError, match="syntax error / bogus"):
        junos.load(refusing, "set bogus", platform)


def test_the_timer_is_in_whole_minutes_and_the_comment_goes_in_the_log(server):
    session = Session()
    junos.commit(session, 2, "why")
    junos.commit(session)
    assert session.sent == [
        "<commit-configuration><confirmed/><confirm-timeout>2</confirm-timeout><log>why</log>"
        "</commit-configuration>", "<commit-configuration/>"]


def test_junos_modules_are_the_configuration_ones(server):
    wanted = core.PLATFORMS["junos"]["models"]
    assert wanted.search("junos-es-conf-interfaces") and wanted.search("junos-conf-root")
    assert not wanted.search("junos-es-rpc-bgp") and not re.search(wanted, "ietf-inet-types")


class Router(Session):
    """A router with a configuration, the one before its last commit, and a candidate."""
    def __init__(self, answers, running, previous):
        super().__init__(answers)
        self.running = self.candidate = running
        self.previous = previous

    def get_config(self, source, filter=None):
        return type("Reply", (), {"data_xml": getattr(self, source)})

    def locked(self, target):
        return contextlib.nullcontext()

    def discard_changes(self):
        self.candidate = self.running

    def dispatch(self, element):
        name = etree.QName(element).localname
        if name == "load-configuration" and element.get("rollback") == "1":
            self.candidate = self.previous
        if name == "commit-configuration":
            self.running = self.candidate
        return super().dispatch(element)


PENDING = {"get-commit-information":
           HISTORY % "<commit-confirmed>rollback pending</commit-confirmed>"}


@pytest.fixture
def vsrx(server, monkeypatch):
    def use(router):
        monkeypatch.setitem(core.DEVICES, "vsrx2", {"platform": "junos"})
        monkeypatch.setattr(models, "lists", lambda session, platform: None)
        monkeypatch.setattr(core, "netconf",
                            lambda name, timeout=60: contextlib.nullcontext(router))
        return router
    return use


def test_a_pending_confirmed_commit_is_taken_back_with_rollback_1(server, vsrx):
    changed = reply(RUNNING.replace("to-vsrx1", "x"))
    router = vsrx(Router(PENDING, changed, reply(RUNNING)))
    out = server.rollback_commit("vsrx2", comment="checks failed")
    assert out.startswith("Rolled back on vsrx2")
    assert out.endswith("- interfaces interface[ge-0/0/0] description = x\n"
                        "+ interfaces interface[ge-0/0/0] description = to-vsrx1")
    assert router.running == reply(RUNNING)
    assert router.sent[-2:] == ['<load-configuration rollback="1"/>',
                                "<commit-configuration><log>checks failed</log>"
                                "</commit-configuration>"]


def test_nothing_is_taken_back_unless_a_confirmed_commit_is_pending(server, vsrx):
    changed = reply(RUNNING.replace("to-vsrx1", "x"))
    # Confirmed, or rolled back by its timer: rollback 1 is then some other change.
    router = vsrx(Router({"get-commit-information": HISTORY % "<log>a comment</log>"},
                         changed, reply(RUNNING)))
    assert "no confirmed commit is pending" in server.rollback_commit("vsrx2")
    # Somebody else's uncommitted changes would be thrown away by loading a rollback.
    router = vsrx(Router(PENDING, changed, reply(RUNNING)))
    router.candidate = reply(RUNNING.replace("to-vsrx1", "theirs"))
    assert "uncommitted changes" in server.rollback_commit("vsrx2")
    # Nothing to put back.
    router = vsrx(Router(PENDING, changed, changed))
    assert "nothing to put back" in server.rollback_commit("vsrx2")
    assert router.running == changed
    assert not any("commit-configuration" in sent or "load-configuration" in sent
                   for sent in router.sent[:-1])
