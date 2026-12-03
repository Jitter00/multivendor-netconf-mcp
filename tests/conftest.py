import pytest

from multivendor_netconf_mcp import server as module


@pytest.fixture(scope="session")
def server():
    return module
