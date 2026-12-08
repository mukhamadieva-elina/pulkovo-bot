from db_support import database_url
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from pulkovo.auth import AdminAccount, password_matches
from pulkovo.config import Config
from pulkovo.db import Database
from pulkovo.web import create_app
from test_web_fastapi import csrf


class AdminAccountTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.cfg=Config(database_url(self),data_directory=Path(folder.name),admin_password='initial-password',secret_key='test-secret')
        self.db=Database(self.cfg.database_url)
        self.app=create_app(self.cfg,self.db)
        self.account=AdminAccount(self.db)
        self.client=TestClient(self.app,follow_redirects=False);self.addCleanup(self.client.close)

    def login(self,client=None,password='initial-password',username='admin'):
        client=client or self.client
        return client.post('/login',data={'csrf':csrf(client.get('/login').text),'username':username,'password':password})

    def test_only_named_admin_can_log_in_and_database_has_no_plain_password(self):
        self.assertEqual(self.login(username='other').status_code,200)
        self.assertEqual(self.login().status_code,303)
        encoded=self.account.current()['password_hash']
        self.assertNotIn(self.cfg.admin_password,encoded)
        self.assertTrue(password_matches(self.cfg.admin_password,encoded))

    def test_change_password_revokes_all_sessions_and_survives_restart(self):
        other=TestClient(self.app,follow_redirects=False);self.addCleanup(other.close)
        self.login();self.login(other)
        page=self.client.get('/account/password')
        self.assertIn('autocomplete="off"',page.text)
        self.assertNotIn('initial-password',page.text)
        self.assertIn('password.js',page.text)
        result=self.client.post('/account/password',data={'csrf':csrf(page.text),'current_password':'initial-password','new_password':'new-test-password','confirm_password':'new-test-password'})
        self.assertEqual(result.status_code,303)
        self.assertEqual(other.get('/cards').headers['location'],'/login')
        self.assertEqual(self.client.get('/cards').status_code,303)
        self.assertEqual(self.login().status_code,200)
        self.assertEqual(self.login(password='new-test-password').status_code,303)
        restarted=AdminAccount(Database(self.db.dsn),'outdated-env-password')
        self.assertIsNotNone(restarted.authenticate('admin','new-test-password'))
        self.assertIsNone(restarted.authenticate('admin','outdated-env-password'))

    def test_bad_current_short_mismatch_and_stale_version_are_rejected(self):
        for current,new,confirm,version in [('wrong','new-test-password','new-test-password',1),('initial-password','short','short',1),('initial-password','new-test-password','different-password',1),('initial-password','new-test-password','new-test-password',0)]:
            with self.assertRaises(ValueError):
                self.account.change_password(current,new,confirm,version)
        self.assertEqual(self.account.authenticate('admin','initial-password'),1)
        self.login()
        self.assertEqual(self.client.post('/account/password',data={'current_password':'initial-password'}).status_code,400)

    def test_local_recovery_revokes_existing_sessions(self):
        self.login();self.account.reset_password('recovered-password','recovered-password')
        self.assertEqual(self.client.get('/cards').status_code,303)
        self.assertEqual(self.login(password='recovered-password').status_code,303)

    def test_https_cookie_on_server(self):
        client=TestClient(create_app(replace(self.cfg,admin_https_only=True),self.db),base_url='https://testserver')
        self.addCleanup(client.close)
        self.assertIn('secure',client.get('/login').headers['set-cookie'].lower())
