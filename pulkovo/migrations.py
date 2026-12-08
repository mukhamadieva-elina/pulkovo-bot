"""Transactional, checksum-verified PostgreSQL migrations, serialized across processes."""

import hashlib
import time
from pathlib import Path

from .storage import MIGRATION_LOCK, WRITE_LOCK


def migrate(dsn, directory=None):
    import psycopg
    files = sorted((Path(directory) if directory else Path(__file__).parent / 'sql').glob('[0-9][0-9][0-9]_*.sql'))
    with psycopg.connect(dsn, connect_timeout=10) as con:
        con.execute('SELECT pg_advisory_xact_lock(%s)', (MIGRATION_LOCK,))
        con.execute('SELECT pg_advisory_xact_lock(%s)', (WRITE_LOCK,))
        con.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at DOUBLE PRECISION NOT NULL)')
        applied = dict(con.execute('SELECT version,checksum FROM schema_migrations'))
        if set(applied) - {f.stem for f in files}:
            raise RuntimeError('База новее приложения: отсутствуют файлы примененных миграций PostgreSQL.')
        changed = []
        for file in files:
            raw = file.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if file.stem in applied:
                if applied[file.stem] != digest:
                    raise RuntimeError(f'Изменена примененная миграция {file.name}. Создайте новую миграцию.')
                continue
            con.execute(raw.decode(), prepare=False)
            con.execute('INSERT INTO schema_migrations VALUES (%s,%s,%s)', (file.stem, digest, time.time()))
            changed.append(file.stem)
        return changed
