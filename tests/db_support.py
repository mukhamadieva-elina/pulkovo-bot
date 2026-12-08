"""Disposable PostgreSQL schemas for behavior tests, never the application's DB."""

import os
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


def test_database_url():
    dsn = os.getenv('PULKOVO_TEST_DATABASE_URL', '')
    if not dsn:
        raise RuntimeError('Start compose.test.yaml and run scripts/test-postgres.py; tests require PostgreSQL.')
    name = conninfo_to_dict(dsn).get('dbname', '')
    if not (name.startswith('test_') or name.endswith('_test')):
        raise RuntimeError('Test database name must start with test_ or end with _test.')
    return dsn


def database_url(test):
    root = test_database_url()
    schema = 'pulkovo_test_' + uuid.uuid4().hex
    with psycopg.connect(root, autocommit=True) as con:
        con.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))

    def cleanup():
        with psycopg.connect(root, autocommit=True) as con:
            con.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))

    test.addCleanup(cleanup)
    parts = urlsplit(root)
    query = dict(parse_qsl(parts.query))
    query['options'] = '-csearch_path=' + schema
    return urlunsplit(parts._replace(query=urlencode(query)))
