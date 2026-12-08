"""Serialize schema upgrades across Vercel container cold starts."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.db.session import get_engine

MIGRATION_LOCK_ID = 71010502


def main() -> None:
    engine = get_engine()
    config = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    if engine.dialect.name != 'postgresql':
        command.upgrade(config, 'head')
        return
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
        connection.execute(text('SELECT pg_advisory_lock(:key)'), {'key': MIGRATION_LOCK_ID})
        try:
            command.upgrade(config, 'head')
        finally:
            connection.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': MIGRATION_LOCK_ID})


if __name__ == '__main__':
    main()
