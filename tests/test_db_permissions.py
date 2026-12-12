"""File creation through the application's direct SQLite entry point."""
import os
import stat
import subprocess
import sys
from pathlib import Path


def test_direct_database_start_creates_private_database_and_sidecars(tmp_path):
    path = tmp_path / "nested" / "data" / "bot.sqlite3"
    command = """
import os
import stat
from pathlib import Path
os.umask(0o022)
import database

database.init_db()
with database.get_db() as conn:
    conn.execute("CREATE TABLE permission_probe(id INTEGER)")
    conn.commit()
    path = Path(database.DB_PATH)
    for candidate in (path, path.with_suffix(".sqlite3-wal"), path.with_suffix(".sqlite3-shm")):
        assert stat.S_IMODE(candidate.stat().st_mode) == 0o600, candidate
    for parent in (path.parent, path.parent.parent):
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700, parent
"""
    env = {**os.environ, "DB_PATH": str(path), "BACKUP_DIR": str(tmp_path / "backups")}
    result = subprocess.run([sys.executable, "-c", command], cwd=Path(__file__).resolve().parents[1],
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
