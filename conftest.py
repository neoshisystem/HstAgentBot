"""Server-side pytest bootstrap: stop a local ``.env`` from changing test behaviour.

``config.py`` calls ``load_dotenv(dotenv_path=ENV_PATH)`` at import time, so every
flag in a developer's ``.env`` leaks into the test session. That is not cosmetic:

* ``V52_MIGRATIONS_ENABLED=1`` makes ``database.init_db`` apply the migrations, so the
  explicit ``apply_migrations(...)`` call a test then makes returns ``[]`` and
  ``assert len(...) == 18`` fails. One local run showed **54 failures** for a reason
  that had nothing to do with the code under test.
* ``V52_UI_ENABLED=1`` flips ``_v52_ui_enabled()`` on, which routes the legacy
  ``reset_sub`` callbacks into the v5.2 preview and breaks the tests that pin the
  legacy behaviour.

CI has no ``.env``, so the canonical run sees these flags unset. This module pins them
before ``config`` is first imported; ``load_dotenv`` does not override a variable that
is already present. Valid explicit test settings are honored, while malformed
routing identifiers fall back to the defaults used in CI.
"""
from __future__ import annotations

import base64
import os

import pytest

#: Flags a local ``.env`` may leak into the test session. Empty reproduces CI.
_LEAKED_FLAGS = ("V52_MIGRATIONS_ENABLED", "V52_UI_ENABLED", "BACKUP_ENCRYPTION_KEY")

for _flag in _LEAKED_FLAGS:
    os.environ.setdefault(_flag, "")

_ROUTING_DEFAULTS = {
    "ADMIN_TELEGRAM_ID": "0",
    "MAIN_GROUP_ID": "0",
    "SANDBOX_GROUP_ID": "0",
    "OPERATIONAL_LOGS_TOPIC_ID": "10",
    "BACKUPS_TOPIC_ID": "20",
    "ADMIN_DM_LOGS_TOPIC_ID": "0",
    "REP_LOGS_TOPIC_ID": "0",
}

for _name, _default in _ROUTING_DEFAULTS.items():
    try:
        int(os.environ.setdefault(_name, _default))
    except ValueError:
        os.environ[_name] = _default

del _flag, _name, _default

#: Values pinned before collection imports any test module.  A test module
#: that assigns ``os.environ[...]`` at import time (the CP0166 synthetic
#: operations tests set a backup key that way) must not change what every
#: later test sees, so each test starts from these pinned values again.
#: Fixtures and ``monkeypatch.setenv`` in a test still override them.
_PINNED_ENV = {flag: os.environ.get(flag, "") for flag in _LEAKED_FLAGS}

#: The synthetic operations tests encrypt sealed envelopes and historically
#: installed this key at import time; conftest now supplies it only to them.
_SYNTHETIC_KEY_MODULES = {"test_cp0166_operations"}
_SYNTHETIC_BACKUP_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    for flag, value in _PINNED_ENV.items():
        os.environ[flag] = value
    module_name = getattr(getattr(item, "module", None), "__name__", "")
    if module_name.rsplit(".", 1)[-1] in _SYNTHETIC_KEY_MODULES:
        if not os.environ.get("BACKUP_ENCRYPTION_KEY"):
            os.environ["BACKUP_ENCRYPTION_KEY"] = _SYNTHETIC_BACKUP_KEY
    return (yield)
