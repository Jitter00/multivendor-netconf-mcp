"""IOS XR: the change list reads the unified models."""
import pytest

from multivendor_netconf_mcp import core, diff

IFACES = '<interfaces xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-interface-cfg">%s</interfaces>'
BGP = ('<router xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-router-bgp-cfg"><bgp><as>'
       "<as-number>65001</as-number><neighbors><neighbor><neighbor-address>10.0.3.2"
       "</neighbor-address><shutdown/></neighbor></neighbors></as></bgp></router>")
DESC = IFACES % ("<interface><interface-name>GigabitEthernet0/0/0/0</interface-name>"
                 "<description>to xr2</description></interface>")
SSH = '<ssh xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-ssh-cfg"><server/></ssh>'
# Change lists as the lab server printed them on IOS XRv 9000, IOS XR 7.11.1.
BGP_DIFF = "+ router bgp as[65001] neighbors neighbor[10.0.3.2] shutdown"
DESC_DIFF = "+ interfaces interface[GigabitEthernet0/0/0/0] description = to xr2"
SSH_DIFF = ("- ssh server v2\n- ssh server vrfs vrf[default] vrf-name = default\n"
            "- ssh server netconf vrfs vrf[default] vrf-name = default")


# The same interface in both model families, as the router returns it.
LEGACY = ('<interface-configurations xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-ifmgr-cfg">'
          "<interface-configuration><active>act</active><interface-name>GigabitEthernet0/0/0/0"
          "</interface-name>%s</interface-configuration></interface-configurations>")
UM = IFACES % ("<interface><interface-name>MgmtEth0/RP0/CPU0/0</interface-name></interface>"
               "<interface><interface-name>GigabitEthernet0/0/0/0</interface-name>%s</interface>")
HOST = ('<hostname xmlns="http://cisco.com/ns/yang/Cisco-IOS-XR-um-hostname-cfg">'
        "<system-network-name>%s</system-network-name></hostname>")


def reply(description="", host="xr1"):
    return ('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">' + LEGACY % description
            + UM % description + HOST % host + "</data>")


def test_the_servers_change_list_reads_the_unified_models_only(server):
    platform = core.PLATFORMS["iosxr"]
    assert diff.changes(reply(), reply("<description>to xr2</description>"), platform) == [DESC_DIFF]
    assert diff.changes(reply(), reply(host="other"), platform) == [
        "- hostname system-network-name = xr1", "+ hostname system-network-name = other"]
    assert diff.changes(reply(), reply(), platform) == []


def test_a_change_has_to_be_written_in_the_unified_models(server):
    platform = core.PLATFORMS["iosxr"]
    for text in (LEGACY % "<shutdown/>", "not xml", "<config/>"):
        with pytest.raises(ValueError):
            core.config_element(text, platform)
    assert len(core.config_element(DESC, platform)) == 1
