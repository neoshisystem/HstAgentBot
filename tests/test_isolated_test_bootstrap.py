"""Collection uses deterministic routing settings despite invalid local configuration."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize("settings_source", ["dotenv", "environment"])
def test_invalid_local_routing_settings_do_not_block_test_collection(tmp_path, settings_source):
    root = Path(__file__).resolve().parents[1]
    for name in ("config.py", "conftest.py", "private_db_paths.py"):
        shutil.copy2(root / name, tmp_path / name)
    default_settings = {
        "ADMIN_TELEGRAM_ID": 0,
        "MAIN_GROUP_ID": 0,
        "SANDBOX_GROUP_ID": 0,
        "OPERATIONAL_LOGS_TOPIC_ID": 10,
        "BACKUPS_TOPIC_ID": 20,
        "ADMIN_DM_LOGS_TOPIC_ID": 0,
        "REP_LOGS_TOPIC_ID": 0,
    }
    env = {name: value for name, value in os.environ.items() if name not in default_settings}
    env.update(DB_PATH=str(tmp_path / "db.sqlite3"), BACKUP_DIR=str(tmp_path / "backups"),
               MAIN_GROUP_ID="-10042")
    invalid = {name: "invalid-number" for name in default_settings if name != "MAIN_GROUP_ID"}
    if settings_source == "environment":
        env.update(invalid)
    else:
        (tmp_path / ".env").write_text("\n".join(f"{name}={value}" for name, value in invalid.items()),
                                       encoding="utf-8")
    expected = {**default_settings, "MAIN_GROUP_ID": -10042}
    (tmp_path / "test_import.py").write_text(
        "import config\nimport pytest\n"
        f"assert {{name: getattr(config, name) for name in {list(expected)!r}}} == {expected!r}\n"
        "def test_fixture_can_still_override_routing(monkeypatch):\n"
        "    monkeypatch.setattr(config, 'MAIN_GROUP_ID', -10043)\n"
        "    assert config.MAIN_GROUP_ID == -10043\n",
        encoding="utf-8",
    )
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_import.py"],
                            cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
