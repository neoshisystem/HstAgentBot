"""Filesystem preparation shared by SQLite configuration and connections."""
import os
from pathlib import Path


def ensure_db_parent(db_path):
    """Create each missing database directory with service-user access only."""
    def create(directory):
        if directory.is_dir():
            return
        create(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)

    if db_path and db_path != ":memory:":
        create(Path(os.path.abspath(db_path)).parent)
