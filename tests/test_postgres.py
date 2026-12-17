from db_support import database_url
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pulkovo.db import Database
from pulkovo.storage import pg_parameters


class ParameterTests(unittest.TestCase):
    def test_only_parameters_outside_literals_are_replaced(self):
        query = "SELECT '?', '100%', \"a?\" FROM requests WHERE text LIKE ? -- ? comment\nAND peer_id=?"
        self.assertEqual(pg_parameters(query), "SELECT '?', '100%%', \"a?\" FROM requests WHERE text LIKE %s -- ? comment\nAND peer_id=%s")


class PostgreSQLTests(unittest.TestCase):
    def setUp(self):
        self.dsn = database_url(self)
        self.db = Database(self.dsn)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_duplicate_ingress_and_session_creation_under_concurrency(self):
        self.db.conversation(11)
        self.db.record_consent(11,11,'accepted','consent')
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _:self.db.enqueue(11,11,'same-vk-event','Вопрос'),range(12)))
        self.assertEqual(self.db.one('SELECT count(*) n FROM requests')['n'],1)
        self.assertEqual(self.db.one('SELECT count(*) n FROM dialogue_sessions WHERE closed_at IS NULL')['n'],1)

    def test_migrations_are_idempotent_concurrent_and_detect_changed_file(self):
        from pulkovo.migrations import migrate
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _:migrate(self.dsn),range(4))),[[],[],[],[]])
        folder=Path(self.temp.name)/'migrations';folder.mkdir()
        source=Path(__file__).resolve().parents[1]/'pulkovo/sql/001_initial.sql'
        for file in source.parent.glob('*.sql'):
            (folder/file.name).write_bytes(file.read_bytes())
        (folder/source.name).write_text(source.read_text()+'\n-- changed\n')
        with self.assertRaisesRegex(RuntimeError,'Изменена примененная миграция'):
            migrate(self.dsn,folder)

    def test_failed_migration_rolls_back_entire_file(self):
        from pulkovo.migrations import migrate
        folder=Path(self.temp.name)/'migrations';folder.mkdir()
        source=Path(__file__).resolve().parents[1]/'pulkovo/sql/001_initial.sql'
        for file in source.parent.glob('*.sql'):
            (folder/file.name).write_bytes(file.read_bytes())
        (folder/'009_failed.sql').write_text('CREATE TABLE should_not_exist(id INTEGER); SELECT * FROM absent_table;')
        import psycopg
        with self.assertRaises(psycopg.Error):
            migrate(self.dsn,folder)
        self.assertIsNone(self.db.one("SELECT to_regclass('should_not_exist') AS name")['name'])
        self.assertEqual(len(self.db.all('SELECT * FROM schema_migrations')),8)

    def test_upgrade_preserves_existing_request_and_adds_default(self):
        from pulkovo.migrations import migrate
        import psycopg
        dsn = database_url(self)
        folder = Path(self.temp.name) / 'initial'
        folder.mkdir()
        source = Path(__file__).resolve().parents[1] / 'pulkovo/sql/001_initial.sql'
        (folder / source.name).write_bytes(source.read_bytes())
        migrate(dsn, folder)
        with psycopg.connect(dsn) as con:
            con.execute('INSERT INTO conversations(peer_id,user_id,updated_at) VALUES (11,11,100)')
            con.execute("""INSERT INTO requests(event_key,peer_id,user_id,input_type,text,random_id,created_at,updated_at)
                VALUES ('preserved',11,11,'text','Вопрос пассажира',123,100,100)""")
        self.assertEqual(migrate(dsn), ['002_answer_cards','003_feedback_sessions','004_feedback_confirmation','005_separate_feedback_prompt','006_feedback_prompt_cleanup','007_keep_feedback_messages','008_incoming_recovery'])
        db = Database(dsn)
        row = db.one("SELECT event_key,text,answer_cards FROM requests")
        self.assertEqual(row, {'event_key': 'preserved', 'text': 'Вопрос пассажира', 'answer_cards': '[]'})

    def test_database_enforces_foreign_keys_and_survey_constraints(self):
        import psycopg
        self.db.conversation(11)
        request = self.db.enqueue(11,11,'constraints','Вопрос')
        with self.assertRaises(psycopg.IntegrityError):
            self.db.execute('UPDATE requests SET session_id=999999 WHERE id=?', (request,))
        self.assertNotEqual(self.db.one('SELECT session_id FROM requests')['session_id'], 999999)
        with self.assertRaises(psycopg.IntegrityError):
            self.db.execute("""INSERT INTO feedback_surveys
                (peer_id,request_id,generation,activity_request_id,last_activity_at,due_at,token,random_id,text,
                 rating_scale,rating_stars,created_at,updated_at)
                VALUES (11,?,0,?,100,100,'invalid-stars',456,'Оцените','stars',6,100,100)""", (request,request))
        self.assertEqual(self.db.all('SELECT * FROM feedback_surveys'), [])

    def test_singleton_bot_lock_and_transaction_rollback(self):
        with self.db.bot_lock():
            with self.assertRaisesRegex(RuntimeError,'уже запущен'):
                with self.db.bot_lock(): pass
        with self.db.bot_lock(): pass
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with self.db.connect() as con:
                con.lock_writes()
                con.execute("INSERT INTO resources(key,value) VALUES ('rolled','value')")
                raise RuntimeError('rollback')
        self.assertIsNone(self.db.one("SELECT * FROM resources WHERE key='rolled'"))


if __name__ == '__main__':
    unittest.main()
