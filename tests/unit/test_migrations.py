"""The migrations and the models describe the same PostgreSQL enums."""

import os
import re
import subprocess
import sys
from pathlib import Path

from sqlalchemy import Enum

from backend.shared.models import Base

BACKEND = Path(__file__).resolve().parents[2] / "backend"


def migrated_enums() -> dict[str, list[str]]:
    """Enum labels after every migration, read from the SQL Alembic would run. Needs no database."""
    done = subprocess.run(
        # -P: the folder backend/alembic would hide the installed package.
        [sys.executable, "-P", "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": "postgresql+asyncpg://offline/none",
            "DEBUG": "true",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    # A later change of an enum is not read below, so it must not pass unseen.
    assert "ALTER TYPE" not in done.stdout, "teach this test to follow ALTER TYPE"
    created = re.findall(r"CREATE TYPE (\w+) AS ENUM \(([^)]*)\)", done.stdout)
    return {name: re.findall(r"'([^']*)'", labels) for name, labels in created}


def test_models_send_the_enum_labels_the_migrations_create():
    """SQLite keeps an enum as text, so no other test sees PostgreSQL refuse a label."""
    models = {
        column.type.name: column.type.enums
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, Enum)
    }
    assert "llmprovidertype" in models
    assert models == migrated_enums()
