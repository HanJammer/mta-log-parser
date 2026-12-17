"""The client address behind reverse proxies (``TRUSTED_PROXIES``)."""
import pytest

from mlp import settings
from mlp.security import client_ip


@pytest.fixture
def proxies(monkeypatch):
    def set_(*nets):
        monkeypatch.setattr(settings, 'trusted_proxies', list(nets))
    return set_


def test_without_trusted_proxies_the_header_is_ignored(proxies):
    proxies()
    assert client_ip('172.20.0.5', '198.51.100.7') == '172.20.0.5'


def test_a_client_cannot_choose_its_address(proxies):
    proxies('172.20.0.0/16')
    # the connection does not come from a trusted proxy: its X-Forwarded-For is the client's own text
    assert client_ip('203.0.113.9', '198.51.100.7') == '203.0.113.9'


def test_behind_a_trusted_proxy(proxies):
    proxies('172.20.0.0/16')
    assert client_ip('172.20.0.5', '198.51.100.7') == '198.51.100.7'
    assert client_ip('172.20.0.5', None) == '172.20.0.5'


def test_right_most_untrusted_hop_wins(proxies):
    proxies('172.20.0.0/16', '192.0.2.10')
    # the client sent a forged "1.1.1.1"; the trusted chain appended the real address and its own hops
    assert client_ip('172.20.0.5', '1.1.1.1, 198.51.100.7, 192.0.2.10') == '198.51.100.7'


def test_only_trusted_hops_give_the_left_most(proxies):
    proxies('172.20.0.0/16', '192.0.2.0/24')
    assert client_ip('172.20.0.5', '192.0.2.10, 192.0.2.11') == '192.0.2.10'


def test_garbage_keeps_the_last_trusted_hop(proxies):
    proxies('172.20.0.0/16')
    assert client_ip('172.20.0.5', 'unknown') == '172.20.0.5'


def test_ipv6_and_ports(proxies):
    proxies('fd00::/8')
    assert client_ip('fd00::5', '[2001:db8::7]:51000') == '2001:db8::7'
    assert client_ip('fd00::5', '2001:db8::7') == '2001:db8::7'


def test_a_bad_network_is_ignored(proxies):
    proxies('not-a-network', '172.20.0.0/16')
    assert client_ip('172.20.0.5', '198.51.100.7') == '198.51.100.7'
