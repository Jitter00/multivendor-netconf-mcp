"""Junos: the change list and what the server asks of the router."""
import re

import pytest
from lxml import etree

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
    platform = server.PLATFORMS["junos"]
    assert server.changes(reply(RUNNING), reply(RUNNING.replace(old, new)), platform) == expected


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
    platform = server.PLATFORMS["junos"]
    lists = server.list_keys(YANG, platform["models"], local=True)
    assert lists == {
        "/configuration/security/policies/policy": ["from-zone-name", "to-zone-name"],
        "/configuration/security/policies/policy/policy": ["name"]}
    pair = ("<policy><from-zone-name>trust</from-zone-name><to-zone-name>%s</to-zone-name>"
            "<policy><name>p</name></policy></policy>")
    old = reply("<security><policies>" + pair % "untrust" + "</policies></security>")
    new = reply("<security><policies>" + pair % "dmz" + pair % "untrust"
                + "</policies></security>")
    where = "security policies policy[trust,dmz]"
    assert server.changes(old, new, platform, lists) == [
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


@pytest.mark.parametrize("latest,entry,pending", [
    ("<commit-confirmed>rollback pending</commit-confirmed>", {}, True),
    ("<log>a comment</log>", {}, False),
    # Releases without the marker: told by the comment, when the device list says so.
    ("<comment>commit confirmed, rollback in 2mins</comment>", {}, False),
    ("<comment>commit confirmed, rollback in 2mins</comment>", {"legacy_pending": True}, True),
    ("<log>commit confirmed, rollback in 2mins</log>", {"legacy_pending": True}, False),
])
def test_a_pending_confirmed_commit_is_told_from_the_latest_entry(server, latest, entry, pending):
    session = Session({"get-commit-information": HISTORY % latest})
    assert server._junos_pending(session, entry) is pending


def test_a_change_is_loaded_as_xml_or_as_set_lines(server):
    platform = server.PLATFORMS["junos"]
    session = Session()
    server._junos_load(session, "<configuration><system><services><telnet/></services>"
                                "</system></configuration>", platform)
    sent = etree.fromstring(session.sent[0])
    assert [element.tag for element in sent.iter()][1:] == [
        f"{{{XNM}}}{name}" for name in ("configuration", "system", "services", "telnet")]
    server._junos_load(session, 'set interfaces ge-0/0/0 description "a <b>"', platform)
    assert session.sent[1] == ('<load-configuration action="set" format="text">'
                               '<configuration-set>set interfaces ge-0/0/0 description '
                               '"a &lt;b&gt;"</configuration-set></load-configuration>')
    with pytest.raises(ValueError):
        server._junos_load(session, "<interfaces/>", platform)
    refusing = Session({"load-configuration": (
        "<rpc-reply><load-configuration-results><rpc-error><error-severity>error"
        "</error-severity><error-message>syntax error</error-message><bad-element>bogus"
        "</bad-element></rpc-error></load-configuration-results></rpc-reply>")})
    with pytest.raises(ValueError, match="syntax error / bogus"):
        server._junos_load(refusing, "set bogus", platform)


def test_the_timer_is_in_whole_minutes_and_the_comment_goes_in_the_log(server):
    session = Session()
    server._junos_commit(session, 2, "why")
    server._junos_commit(session)
    assert session.sent == [
        "<commit-configuration><confirmed/><confirm-timeout>2</confirm-timeout><log>why</log>"
        "</commit-configuration>", "<commit-configuration/>"]


def test_junos_modules_are_the_configuration_ones(server):
    wanted = server.PLATFORMS["junos"]["models"]
    assert wanted.search("junos-es-conf-interfaces") and wanted.search("junos-conf-root")
    assert not wanted.search("junos-es-rpc-bgp") and not re.search(wanted, "ietf-inet-types")
