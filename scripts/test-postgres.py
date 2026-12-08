"""Run the entire suite against isolated schemas in a disposable PostgreSQL DB."""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]


def main():
    os.environ.setdefault('PULKOVO_TEST_DATABASE_URL',
        'postgresql://pulkovo_test:test-only-password@127.0.0.1:55433/pulkovo_test')
    from db_support import test_database_url
    import psycopg
    try:
        with psycopg.connect(test_database_url(), connect_timeout=3) as con:
            con.execute('SELECT 1')
    except psycopg.Error:
        raise SystemExit('Test PostgreSQL is unavailable. Run: docker compose -f compose.test.yaml up -d --wait') from None
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromNames(sys.argv[1:]) if sys.argv[1:] else loader.discover(str(ROOT / 'tests'))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    raise SystemExit(not result.wasSuccessful())


if __name__ == '__main__':
    main()
