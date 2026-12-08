"""One-time import of the local SQLite database and file archive into Supabase.

Run from the repository root with Vercel production variables injected:
    vercel env run --environment production -- .\\jin10-server\\.venv\\Scripts\\python.exe .\\jin10-server\\scripts\\migrate_local_data_to_supabase.py --execute

The destination must be a fresh PLUS database. Source files and credentials are
read locally; no secrets are printed.
"""

from __future__ import annotations

import json
import mimetypes
import os
import uuid
import argparse
import base64
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import httpx
from sqlalchemy import MetaData, create_engine, func, select, text
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.sql.sqltypes import Boolean, Date, DateTime, JSON, Numeric, Uuid


ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "jin10-server"
LOCAL_DB = SERVER / "data" / "local-dev.db"
LOCAL_STORAGE = SERVER / "data" / "storage"
TRANSIENT_FILES = {".brief-worker.lock", ".brief-worker-drain", ".brief-worker-heartbeat.json"}
LOCAL_SECRET_FILES = {".team-ai-encryption-key"}


def storage_object_key(key: str) -> str:
    """Mirror the runtime's reversible, ASCII-only Supabase object naming."""
    return 'p-' + base64.urlsafe_b64encode(key.encode('utf-8')).decode('ascii').rstrip('=')


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing Vercel environment variable: {name}")
    return value


def normalized_value(value, column):
    if value is None:
        return None
    kind = column.type
    if isinstance(kind, (PostgresUUID, Uuid)):
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    if isinstance(kind, Boolean):
        return bool(value)
    if isinstance(kind, DateTime) and isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(kind, Date) and isinstance(value, str):
        return date.fromisoformat(value)
    if isinstance(kind, JSON) and isinstance(value, str):
        return json.loads(value)
    if isinstance(kind, Numeric) and isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, memoryview):
        return value.tobytes()
    return value


def ensure_private_bucket() -> None:
    base = required_env("PLUS_SUPABASE_URL").rstrip("/")
    bucket = quote(required_env("PLUS_SUPABASE_STORAGE_BUCKET"), safe="")
    service_key = required_env("PLUS_SUPABASE_SERVICE_ROLE_KEY")
    headers = {"apikey": service_key, "Authorization": f"Bearer {service_key}"}
    response = httpx.get(f"{base}/storage/v1/bucket/{bucket}", headers=headers, timeout=30)
    if response.status_code == 404:
        created = httpx.post(
            f"{base}/storage/v1/bucket",
            headers={**headers, "Content-Type": "application/json"},
            json={"id": required_env("PLUS_SUPABASE_STORAGE_BUCKET"),
                  "name": required_env("PLUS_SUPABASE_STORAGE_BUCKET"), "public": False},
            timeout=30,
        )
        if created.status_code not in (200, 201, 409):
            # Supabase may return 400 when the bucket was concurrently created or
            # when its id already exists. Re-read before treating this as fatal.
            check = httpx.get(f"{base}/storage/v1/bucket/{bucket}", headers=headers, timeout=30)
            if check.status_code == 404:
                detail = " ".join(created.text.split())[:500]
                raise RuntimeError(f"Could not create private Supabase bucket (HTTP {created.status_code}): {detail}")
            check.raise_for_status()
            response = check
        else:
            response = httpx.get(f"{base}/storage/v1/bucket/{bucket}", headers=headers, timeout=30)
    response.raise_for_status()
    if response.json().get("public") is not False:
        raise RuntimeError("Supabase file bucket is public; refusing to import private files")


def upload_storage() -> tuple[int, int]:
    if not LOCAL_STORAGE.is_dir():
        return 0, 0
    files = [path for path in LOCAL_STORAGE.rglob("*")
             if path.is_file() and not path.is_symlink()
             and path.name not in TRANSIENT_FILES and path.name not in LOCAL_SECRET_FILES]
    total_bytes = 0
    bucket = quote(required_env("PLUS_SUPABASE_STORAGE_BUCKET"), safe="")
    base = required_env("PLUS_SUPABASE_URL").rstrip("/")
    service_key = required_env("PLUS_SUPABASE_SERVICE_ROLE_KEY")
    for index, path in enumerate(files, start=1):
        relative = path.relative_to(LOCAL_STORAGE).as_posix()
        key = quote(storage_object_key(relative), safe="")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as source:
            response = httpx.put(
                f"{base}/storage/v1/object/{bucket}/{key}",
                headers={"apikey": service_key, "Authorization": f"Bearer {service_key}",
                         "Content-Type": mime, "x-upsert": "true"},
                content=source,
                timeout=180,
            )
        if response.is_error:
            raise RuntimeError(f"Supabase Storage upload failed (HTTP {response.status_code}, "
                               f"{path.stat().st_size} bytes): {' '.join(response.text.split())[:400]}")
        total_bytes += path.stat().st_size
        if index % 50 == 0 or index == len(files):
            print(f"Uploaded {index}/{len(files)} archived files")
    return len(files), total_bytes


def copy_database() -> dict[str, int]:
    if not LOCAL_DB.is_file():
        raise RuntimeError(f"Local database not found: {LOCAL_DB}")
    database_url = required_env("PLUS_DATABASE_URL")
    source_engine = create_engine(f"sqlite:///{LOCAL_DB.as_posix()}")
    target_engine = create_engine(database_url, pool_pre_ping=True)
    source_meta, target_meta = MetaData(), MetaData()
    source_meta.reflect(bind=source_engine)
    target_meta.reflect(bind=target_engine)
    copied: dict[str, int] = {}
    try:
        with source_engine.connect() as source, target_engine.begin() as target:
            # Migrations have already created the destination schema. Never blend
            # a local import into an existing deployment.
            if "teams" not in target_meta.tables:
                raise RuntimeError("Target Postgres is missing the migrated PLUS schema")
            # Use the migrated destination's FK graph. Some older SQLite
            # schemas lack constraints that were added by later Alembic steps.
            ordered_tables = [table for table in target_meta.sorted_tables
                              if table.name in source_meta.tables]
            source_names = {table.name for table in ordered_tables}
            missing_tables = sorted(name for name in source_names if name not in target_meta.tables
                                    and name != "alembic_version")
            if missing_tables:
                raise RuntimeError("Target schema lacks local tables: " + ", ".join(missing_tables))

            target_data = []
            for name in sorted((source_names & target_meta.tables.keys()) - {"alembic_version"}):
                if target.scalar(select(func.count()).select_from(target_meta.tables[name])):
                    target_data.append(name)
            if target_data:
                raise RuntimeError("Target database is not empty; refusing duplicate import from tables: "
                                   + ", ".join(target_data))

            for ordered_table in ordered_tables:
                name = ordered_table.name
                if name == "alembic_version" or name not in target_meta.tables:
                    continue
                source_table = source_meta.tables[name]
                target_table = target_meta.tables[name]
                source_columns = set(source_table.c.keys())
                target_columns = set(target_table.c.keys())
                columns = [column for column in target_table.columns if column.name in source_columns]
                rows_total = 0
                offset = 0
                while True:
                    batch = source.execute(select(source_table).offset(offset).limit(500)).mappings().all()
                    if not batch:
                        break
                    payload = []
                    for row in batch:
                        item = {column.name: normalized_value(row[column.name], column)
                                for column in columns if column.name in row}
                        absent_required = [column.name for column in target_table.columns
                                           if column.name not in item and not column.nullable
                                           and column.default is None and column.server_default is None
                                           and not column.identity and column.name != "alembic_version"]
                        if absent_required:
                            raise RuntimeError(f"Cannot migrate {name}; required columns are missing: "
                                               + ", ".join(absent_required))
                        payload.append(item)
                    target.execute(target_table.insert(), payload)
                    rows_total += len(payload)
                    offset += len(batch)
                if rows_total:
                    copied[name] = rows_total

            for name, expected_count in copied.items():
                actual_count = target.scalar(select(func.count()).select_from(target_meta.tables[name])) or 0
                if actual_count != expected_count:
                    raise RuntimeError(f"Row count mismatch for {name}: expected {expected_count}, got {actual_count}")

            # Preserve integer primary keys when a table uses a PostgreSQL sequence.
            for table in target_meta.sorted_tables:
                for column in table.columns:
                    if not column.primary_key or not (column.autoincrement or column.identity):
                        continue
                    maximum = target.scalar(select(func.max(column)))
                    sequence = target.scalar(text("SELECT pg_get_serial_sequence(:table_name, :column_name)"),
                                             {"table_name": table.name, "column_name": column.name})
                    if sequence and maximum is not None:
                        target.execute(text("SELECT setval(:sequence, :value, true)"),
                                       {"sequence": sequence, "value": maximum})
    finally:
        source_engine.dispose()
        target_engine.dispose()
    return copied


def preflight() -> tuple[dict[str, int], int, int]:
    if not LOCAL_DB.is_file():
        raise RuntimeError(f"Local database not found: {LOCAL_DB}")
    source_engine = create_engine(f"sqlite:///{LOCAL_DB.as_posix()}")
    target_engine = create_engine(required_env("PLUS_DATABASE_URL"), pool_pre_ping=True)
    source_meta, target_meta = MetaData(), MetaData()
    source_counts: dict[str, int] = {}
    try:
        source_meta.reflect(bind=source_engine)
        target_meta.reflect(bind=target_engine)
        with source_engine.connect() as source, target_engine.connect() as target:
            ordered_tables = source_meta.sorted_tables
            source_names = {table.name for table in ordered_tables}
            missing_tables = sorted(name for name in source_names if name not in target_meta.tables
                                    and name != "alembic_version")
            if missing_tables:
                raise RuntimeError("Target schema lacks local tables: " + ", ".join(missing_tables))
            for source_table in ordered_tables:
                name = source_table.name
                if name == "alembic_version" or name not in target_meta.tables:
                    continue
                target_table = target_meta.tables[name]
                count = source.scalar(select(func.count()).select_from(source_table)) or 0
                if count:
                    source_counts[name] = count
                target_count = target.scalar(select(func.count()).select_from(target_table)) or 0
                if target_count:
                    raise RuntimeError(f"Target table {name} already contains rows; refusing duplicate import")
                source_columns = set(source_table.c.keys())
                absent = [column.name for column in target_table.columns
                          if column.name not in source_columns and not column.nullable
                          and column.default is None and column.server_default is None
                          and not column.identity and column.name != "alembic_version"]
                if absent:
                    raise RuntimeError(f"Cannot migrate {name}; required columns are missing: "
                                       + ", ".join(absent))
    finally:
        source_engine.dispose()
        target_engine.dispose()

    files = [path for path in LOCAL_STORAGE.rglob("*")
             if path.is_file() and not path.is_symlink()
             and path.name not in TRANSIENT_FILES and path.name not in LOCAL_SECRET_FILES]
    return source_counts, len(files), sum(path.stat().st_size for path in files)


def main() -> None:
    parser = argparse.ArgumentParser(description="Import local PLUS data into a fresh Supabase project")
    parser.add_argument("--execute", action="store_true", help="Upload private files and insert local database rows")
    parser.add_argument("--skip-storage", action="store_true",
                        help="Skip file upload when all local files have already been uploaded")
    parser.add_argument("--storage-only", action="store_true",
                        help="Upload files without checking or writing database rows")
    args = parser.parse_args()
    if args.storage_only:
        required_env("PLUS_SUPABASE_URL")
        required_env("PLUS_SUPABASE_SERVICE_ROLE_KEY")
        ensure_private_bucket()
        file_count, file_bytes = upload_storage()
        print(f"Archived files synchronized: {file_count}; bytes: {file_bytes}")
        return
    source_counts, file_count, file_bytes = preflight()
    print(f"Preflight: {len(source_counts)} populated tables, {sum(source_counts.values())} rows, "
          f"{file_count} files ({file_bytes} bytes)")
    if not args.execute:
        print("No changes made. Pass --execute after reviewing this plan.")
        return
    required_env("PLUS_SUPABASE_URL")
    required_env("PLUS_SUPABASE_SERVICE_ROLE_KEY")
    ensure_private_bucket()
    if not args.skip_storage:
        file_count, file_bytes = upload_storage()
        print(f"Archived files uploaded: {file_count}; bytes: {file_bytes}")
    rows = copy_database()
    print("Database rows imported: " + ", ".join(f"{name}={count}" for name, count in rows.items()))


if __name__ == "__main__":
    main()
