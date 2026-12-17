import os
import sys

# Settings are read from the environment at import time: set the test environment before anything imports mlp.
os.environ['MTA'] = 'postfix'
os.environ['LOG_TIMEZONE'] = 'UTC'
os.environ['MAIL_HOST_NAME'] = ''
os.environ['GUI_REFRESH_BLOCK'] = 'false'
os.environ.setdefault('RETHINK_DB', 'mlp_test_parser')
os.environ.setdefault('RETHINK_HOST', 'localhost')
# parser regex overrides of the developer's environment (or a .env file) must not change what the tests parse;
# empty values, because load_dotenv() does not replace variables that are already set
for _f in ('TO', 'FROM', 'SUBJECT', 'SIZE', 'CLIENT', 'RELAY', 'STATUS', 'MESSAGE_ID'):
    os.environ[f'PARSER_{_f}_REGEX'] = ''

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')


def fixture_path(name: str) -> str:
    return os.path.join(FIXTURES, name)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _panel_settings_overlay():
    """Values a test stored in the administration panel must not leak into the next test."""
    yield
    from mlp import config_store
    config_store.reset_overlay()
