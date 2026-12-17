"""
Every setting the administration panel shows has a Polish and a Russian description (``admin.desc.<KEY>``), and the
group names and "applies" labels exist in every locale. English uses the description from the API (the registry).

A setting added to :mod:`mlp.settings_registry` without translations fails here.
"""
import json
import os
import re

import pytest

from mlp.settings_registry import APPLIES, GROUPS, REGISTRY

LOCALES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'web', 'src', 'locales')
TRANSLATED = ('pl', 'ru')
ENV_TOKEN = re.compile(r'\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b')


def _admin(lang: str) -> dict:
    with open(os.path.join(LOCALES, f'{lang}.json'), encoding='utf-8') as fh:
        return json.load(fh)['admin']


@pytest.mark.parametrize('lang', TRANSLATED)
def test_every_setting_has_a_description(lang):
    desc = _admin(lang).get('desc', {})
    keys = {s.key for s in REGISTRY}
    missing = sorted(keys - set(desc))
    stale = sorted(set(desc) - keys)
    assert not missing, f'{lang}.json admin.desc lacks {missing}'
    assert not stale, f'{lang}.json admin.desc has keys that are no setting: {stale}'
    empty = sorted(k for k, v in desc.items() if not isinstance(v, str) or not v.strip())
    assert not empty, f'{lang}.json admin.desc has empty texts: {empty}'


@pytest.mark.parametrize('lang', TRANSLATED)
def test_descriptions_keep_technical_names(lang):
    """Setting names and %s placeholders of the English text stay in the translation; no long dashes."""
    desc = _admin(lang)['desc']
    for s in REGISTRY:
        text = desc[s.key]
        for token in set(ENV_TOKEN.findall(s.description)):
            assert token in text, f'{lang}: {s.key} lost {token}'
        assert text.count('%s') == s.description.count('%s'), f'{lang}: {s.key} %s placeholders differ'
        assert '—' not in text, f'{lang}: {s.key} uses a long dash'


@pytest.mark.parametrize('lang', ('en',) + TRANSLATED)
def test_groups_and_applies_labels(lang):
    admin = _admin(lang)
    assert not [g for g in GROUPS if not admin['group'].get(g)], f'{lang}.json admin.group incomplete'
    assert not [a for a in APPLIES if a != 'now' and not admin['applies'].get(a)], f'{lang}.json admin.applies incomplete'
