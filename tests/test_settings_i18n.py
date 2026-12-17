"""
Every locale of the web UI is complete: every setting the administration panel shows has a description in every
language but English (``admin.desc.<KEY>``; English uses the description from the API, the registry), the group names
and "applies" labels exist everywhere, and every locale has the keys, placeholders and tags of ``en.json``.

A setting or an English text added without translations fails here.
"""
import json
import os
import re

import pytest

from mlp.settings_registry import APPLIES, GROUPS, REGISTRY

LOCALES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'web', 'src', 'locales')
TRANSLATED = tuple(sorted(f[:-5] for f in os.listdir(LOCALES) if f.endswith('.json') and f != 'en.json'))
ENV_TOKEN = re.compile(r'\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b')


def _load(lang: str) -> dict:
    with open(os.path.join(LOCALES, f'{lang}.json'), encoding='utf-8') as fh:
        return json.load(fh)


def _admin(lang: str) -> dict:
    return _load(lang)['admin']


PLURAL = re.compile(r'_(zero|one|two|few|many|other)$')
PLACEHOLDER = re.compile(r'\{\{\s*(\w+)[^}]*\}\}|</?(\w+)>')


def _flat(tree: dict, prefix: str = '') -> dict:
    out = {}
    for k, v in tree.items():
        key = f'{prefix}{k}'
        if isinstance(v, dict):
            out.update(_flat(v, key + '.'))
        else:
            out[key] = v
    return out


def _texts(lang: str) -> dict:
    """Flat key -> list of texts, plural forms folded into their base key, ``admin.desc`` left out."""
    out: dict = {}
    for k, v in _flat(_load(lang)).items():
        if k.startswith('admin.desc.'):
            continue
        out.setdefault(PLURAL.sub('', k), []).append(v)
    return out


def test_there_are_translations():
    assert {'pl', 'ru'} <= set(TRANSLATED)


@pytest.mark.parametrize('lang', TRANSLATED)
def test_locale_has_the_keys_of_english(lang):
    en, other = _texts('en'), _texts(lang)
    missing = sorted(set(en) - set(other))
    extra = sorted(set(other) - set(en))
    assert not missing, f'{lang}.json lacks {missing[:20]} ({len(missing)})'
    assert not extra, f'{lang}.json has keys en.json has not: {extra[:20]}'


@pytest.mark.parametrize('lang', TRANSLATED)
def test_locale_keeps_placeholders_and_tags(lang):
    en, other = _texts('en'), _texts(lang)
    for key, texts in other.items():
        want = {m for t in en.get(key, []) for m in PLACEHOLDER.findall(str(t))}
        for text in texts:
            got = set(PLACEHOLDER.findall(str(text)))
            # a plural form may leave the count out ("one message"), nothing else may be lost or invented
            assert got <= want and want - got <= {('count', '')}, f'{lang}: {key}: {sorted(got)} != {sorted(want)}'


@pytest.mark.parametrize('lang', ('en',) + TRANSLATED)
def test_no_long_dashes(lang):
    bad = sorted(k for k, v in _flat(_load(lang)).items() if '\u2014' in str(v))
    assert not bad, f'{lang}.json uses a long dash in {bad}'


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
