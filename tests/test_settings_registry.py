"""Settings registry (2.8): env parsing compatible with 2.7, strict panel validation."""
import pytest

from mlp import settings
from mlp import settings_registry as reg


def test_registry_parses_like_env():
    s = reg.BY_KEY['HIDDEN_RECIPIENTS']
    assert s.from_text(' a@example.com, *@archive.example.com ,') == ['a@example.com', '*@archive.example.com']
    assert s.to_attr(['A@Example.com']) == ['a@example.com']
    assert reg.BY_KEY['DNS_CACHE_HOURS'].from_text('0') == 1             # clamped like 2.7
    assert reg.BY_KEY['MTA'].from_text(' Exim ') == 'exim'
    assert reg.BY_KEY['HOUSEKEEPING_DAYS'].from_text('') is None
    assert reg.BY_KEY['OAUTH2_PROXY_NAMES'].to_attr(['Proxy-A-*=oauth-a']) == [('proxy-a-*', 'oauth-a')]
    assert reg.BY_KEY['EXCLUDE_GUI_COLUMNS'].to_attr(['mail_from', 'time', 'sasl']) == ['from', 'sasl']
    with pytest.raises(ValueError):
        reg.BY_KEY['MTA'].from_text('qmail')


@pytest.mark.parametrize('key,value', [
    ('MAX_LIMIT', 0), ('MAX_LIMIT', 'abc'), ('MAX_LIMIT', True), ('GUI_REFRESH_BLOCK', 'yes'),
    ('MTA', 'qmail'), ('LDAP_SEARCHFILTER', '(uid=%s)'), ('LDAP_CONNECT', 'dc1.example.com'),
    ('RESOLVE_NETWORKS', ['10.0.0.0/33']), ('DNS_SERVERS', ['dns.example.com']), ('LOG_TIMEZONE', 'Mars/Olympus'),
    ('PARSER_SUBJECT_REGEX', '(unclosed'), ('MAIL_LOG_FILENAME', ['/etc/passwd']),
    ('MAIL_LOG_FILENAME', ['../app/.env']), ('MAIL_DOMAIN', 'two\nlines'), ('OAUTH2_PROXY_NAMES', ['no-equals']),
    ('ADMIN_ONLY_SERVERS', ['bad host']), ('LDAP_ADMIN_GROUP', 'cn=*)(objectClass=*'),
])
def test_registry_rejects(key, value):
    with pytest.raises(ValueError):
        reg.BY_KEY[key].validate(value)


def test_every_settings_attribute_is_in_the_registry():
    for s in reg.REGISTRY:
        if s.attr and not s.shell:
            assert hasattr(settings, s.attr), s.key
