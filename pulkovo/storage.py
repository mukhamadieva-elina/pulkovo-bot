"""PostgreSQL connections, parameter binding and transaction coordination."""

import contextlib
import re

WRITE_LOCK = 724850001
BOT_LOCK = 724850002
MIGRATION_LOCK = 724850003
IDENTITY_TABLES = frozenset(('cards', 'card_versions', 'import_batches', 'consent_events',
                           'requests', 'tickets', 'audit', 'staff_replies', 'operator_outbox',
                           'feedback_surveys', 'dialogue_sessions'))


def validate_database_url(value):
    if not isinstance(value, str) or not value.startswith(('postgresql://', 'postgres://')):
        raise ValueError('Укажите DATABASE_URL в формате postgresql://user@host:5432/database. Поддерживается только PostgreSQL.')
    from psycopg.conninfo import conninfo_to_dict
    try:
        options = conninfo_to_dict(value)
    except Exception:
        raise ValueError('Некорректный DATABASE_URL PostgreSQL.') from None
    if not options.get('dbname'):
        raise ValueError('В DATABASE_URL необходимо указать имя базы PostgreSQL.')
    return value


def pg_parameters(sql):
    """Convert placeholders, never question marks inside SQL literals/identifiers/comments."""
    tokens = re.split(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/)", sql)
    return ''.join(part.replace('%', '%%').replace('?', '%s') if i % 2 == 0
                   else part.replace('%', '%%') for i, part in enumerate(tokens))


class Row:
    """Query row supporting column names, dict(row) and positional values."""
    def __init__(self, names, values):
        self.names, self.values = names, values
        self.positions = {name: i for i, name in enumerate(names)}

    def keys(self):
        return self.names

    def __getitem__(self, key):
        return self.values[self.positions[key]] if isinstance(key, str) else self.values[key]

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)


def row_factory(cursor):
    names = [col.name for col in cursor.description] if cursor.description else []
    return lambda values: Row(names, values)


class Cursor:
    def __init__(self, cursor, capture_id=False):
        self.cursor = cursor
        self.rowcount = cursor.rowcount
        self.lastrowid = None
        if capture_id:
            row = cursor.fetchone()
            self.lastrowid = row[0] if row else None

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()

    def __iter__(self):
        return iter(self.cursor)


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection
        self.write_locked = False

    def lock_writes(self):
        if not self.write_locked:
            self.connection.execute('SELECT pg_advisory_xact_lock(%s)', (WRITE_LOCK,))
            self.write_locked = True

    def execute(self, sql, params=()):
        command = sql.strip().rstrip(';')
        if re.match(r'(?i)^(INSERT|UPDATE|DELETE)\b', command):
            self.lock_writes()
        insert = re.match(r'(?i)^INSERT\s+INTO\s+(\w+)\b', command)
        capture = bool(insert and insert[1].lower() in IDENTITY_TABLES and not re.search(r'(?i)\bRETURNING\b', command))
        if capture:
            command += ' RETURNING id'
        return Cursor(self.connection.execute(pg_parameters(command), tuple(params)), capture)

    def executemany(self, sql, params):
        # Batches here are small settings/import operations within one transaction.
        for row in params:
            self.execute(sql, row)


@contextlib.contextmanager
def pg_connect(dsn):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    options = conninfo_to_dict(dsn).get('options', '')
    with psycopg.connect(dsn, row_factory=row_factory, connect_timeout=10,
                         options=options+' -c statement_timeout=60000 -c lock_timeout=15000 -c idle_in_transaction_session_timeout=60000') as con:
        yield PostgresConnection(con)
