import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pulkovo.config import Config
from pulkovo.db import Database


class ConfigTests(unittest.TestCase):
    def test_only_explicit_postgres_url_is_accepted(self):
        for value in ('', 'data/bot.db', Path('data/bot.db'), 'mysql://host/database', 'postgresql://localhost'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Config(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                Database(value)

    def test_missing_database_does_not_fall_back_to_file(self):
        with patch.dict(os.environ, {}, clear=True), patch('pulkovo.config.load_dotenv'):
            with self.assertRaisesRegex(ValueError, 'DATABASE_URL'):
                Config.load()

    def test_secret_files_and_data_directory_are_independent_of_database(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'password').write_text('private-test-value\n')
            with patch.dict(os.environ, {
                'DATABASE_URL': 'postgresql://app@localhost/test_config',
                'PGPASSWORD_FILE': 'password', 'APP_DATA_DIR': 'runtime',
            }, clear=True), patch('pulkovo.config.ROOT', root), patch('pulkovo.config.load_dotenv'):
                config = Config.load()
                self.assertEqual(config.data_dir, root/'runtime')
                self.assertEqual(os.environ['PGPASSWORD'], 'private-test-value')

    def test_invalid_url_does_not_expose_credentials(self):
        with self.assertRaises(ValueError) as caught:
            Config('postgresql://user:secret-value@host/db?not_a_libpq_option=value')
        self.assertNotIn('secret-value', str(caught.exception))
