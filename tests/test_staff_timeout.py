from db_support import database_url
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from pulkovo.config import Config
from pulkovo.db import Database
from pulkovo.engine import Engine
from pulkovo.operator import OperatorInbox
from pulkovo.vk_staff import StaffReplySync


class UnansweredStaffTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.now=1800000000
        clock=patch('time.time',side_effect=lambda:self.now);clock.start();self.addCleanup(clock.stop)
        self.db=Database(database_url(self))
        self.cfg=Config(self.db.dsn,data_directory=Path(folder.name),group_id=123)
        self.engine=Engine(self.db,Mock(),self.cfg)
        self.db.set_settings({'consent_ready':'true'})
        self.db.conversation(11)
        self.db.record_consent(11,11,'accepted','consent')
        self.engine.receive(11,11,'123:11:10','оператор',vk_cmid=10,vk_date=self.now)
        self.db.execute("UPDATE requests SET status='done'")
        self.ticket=self.db.one('SELECT * FROM tickets')
        self.incoming=dict(peer_id=11,from_id=11,conversation_message_id=10,date=self.now)
        self.api=Mock()
        self.api.messages.getHistory.return_value={'items':[self.incoming]}
        self.sync=StaffReplySync(self.db,self.engine,self.api)
        self.now+=86400

    def expire(self):
        return self.sync.sync_ticket(self.ticket,close_inactive=True)

    def test_exact_deadline_closes_once_and_queues_notice(self):
        self.now-=1;self.assertFalse(self.expire());self.now+=1
        self.assertTrue(self.expire());self.assertFalse(self.expire())
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.one('SELECT important FROM vk_conversation_marks')['important'],0)
        self.assertEqual(self.db.one('SELECT closure_reason FROM tickets')['closure_reason'],'staff_timeout')
        self.assertEqual(self.db.one('SELECT closure_reason FROM dialogue_sessions')['closure_reason'],'staff_timeout')
        transport=Mock();self.assertTrue(self.engine.deliver(transport))
        self.assertIn('сотрудник не ответил',transport.send.call_args.args[1])
        self.assertEqual(self.db.one("SELECT count(*) n FROM requests WHERE input_type='service'")['n'],1)
        timeline=OperatorInbox(self.db).timeline(11)
        self.assertEqual(len([m for m in timeline if m['kind']=='user']),1)
        self.assertTrue(any('сотрудник не ответил' in m['text'] for m in timeline))
        self.engine.ai.route.assert_not_called()
        old=self.db.one('SELECT id FROM dialogue_sessions')['id']
        ident=self.engine.receive(11,11,'new','Где парковка?')
        self.assertNotEqual(self.db.one('SELECT session_id FROM requests WHERE id=?',(ident,))['session_id'],old)

    def test_manual_hold_pending_delivery_and_pause_block_return(self):
        self.db.pause_auto_close(11,self.ticket['id'],True);self.assertFalse(self.expire())
        self.db.pause_auto_close(11,self.ticket['id'],False)
        self.db.execute('UPDATE conversations SET bot_paused_until=?',(self.now+1,));self.assertFalse(self.expire())
        self.db.execute('UPDATE conversations SET bot_paused_until=0')
        inbox=OperatorInbox(self.db)
        ident=inbox.queue(11,'Ответ','Сотрудник','long-test-key-value',inbox.revision(11))
        for status in ('pending','sending','failed'):
            self.db.execute('UPDATE operator_outbox SET status=?',(status,));self.assertFalse(self.expire())
        self.db.execute("UPDATE operator_outbox SET status='cancelled'")
        self.assertTrue(self.expire())

    def test_vk_error_unknown_outgoing_or_empty_history_defers(self):
        self.api.messages.getHistory.side_effect=requests.ConnectionError()
        self.assertEqual(self.sync.sync_open_tickets(threading.Event()),0)
        self.api.messages.getHistory.side_effect=None
        for items in ([],[dict(peer_id=11,from_id=-123,date=self.now,conversation_message_id=11)]):
            self.api.messages.getHistory.return_value={'items':items};self.assertFalse(self.expire())
        self.assertTrue(self.db.conversation(11)['human_mode'])

    def test_staff_reply_in_history_prevents_timeout_and_waits_for_passenger(self):
        reply=dict(peer_id=11,from_id=-123,admin_author_id=99,date=self.now,conversation_message_id=11,text='Поможем')
        self.api.messages.getHistory.return_value={'items':[self.incoming,reply]}
        self.expire()
        self.assertEqual(self.db.one('SELECT status FROM tickets')['status'],'waiting_user')
        self.assertIsNone(self.db.one("SELECT 1 FROM requests WHERE outcome='staff_timeout'"))

    def test_new_question_while_open_does_not_move_staff_deadline(self):
        self.engine.receive(11,11,'followup','Есть новости?')
        self.engine.process(self.engine.claim())
        self.assertEqual(self.db.one('SELECT staff_wait_started_at t FROM tickets')['t'],self.ticket['created_at'])
        self.assertTrue(self.expire())

    def test_new_question_cancels_obsolete_notice_and_delivery_failure_never_handoffs(self):
        self.expire()
        ident=self.engine.receive(11,11,'new','Где парковка?')
        transport=Mock();self.engine.deliver(transport);transport.send.assert_not_called()
        self.assertFalse(self.db.conversation(11)['human_mode'])

    def test_failed_notice_uses_stable_id_and_does_not_reopen_ticket(self):
        self.expire();transport=Mock();transport.send.side_effect=OSError()
        for _ in range(3):
            self.engine.deliver(transport);self.now+=11
        self.assertEqual(transport.send.call_count,3)
        self.assertEqual(len({c.args[3] for c in transport.send.call_args_list}),1)
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.one('SELECT status FROM tickets')['status'],'closed')

    def test_timeout_does_not_grant_ai_consent(self):
        self.db.record_consent(11,11,'declined','decline')
        self.expire();transport=Mock();self.engine.deliver(transport)
        transport.send.assert_called_once();self.assertFalse(self.db.allowed(11))

    def test_staff_reply_followed_by_new_question_restarts_wait(self):
        reply=dict(peer_id=11,from_id=-123,admin_author_id=99,date=self.now-10,conversation_message_id=11,text='Ответ')
        ident=self.engine.receive(11,11,'followup','Новый вопрос',vk_cmid=12,vk_date=self.now)
        self.engine.process(self.engine.claim())
        self.engine.receive_reply(reply,'staff-late')
        state=self.db.one('SELECT * FROM tickets')
        self.assertEqual(state['status'],'open')
        self.assertEqual(state['staff_wait_started_at'],self.now)
        self.assertFalse(self.db.expire_unanswered_ticket(state['id']))

    def test_history_new_question_after_staff_reply_restarts_deadline(self):
        reply=dict(peer_id=11,from_id=-123,admin_author_id=99,date=self.now-10,conversation_message_id=11,text='Ответ')
        incoming=self.incoming|dict(conversation_message_id=12,date=self.now)
        self.api.messages.getHistory.return_value={'items':[self.incoming,reply,incoming]}
        self.expire()
        state=self.db.one('SELECT * FROM tickets')
        self.assertEqual(state['status'],'open')
        self.assertEqual(state['staff_wait_started_at'],self.now)
        self.assertTrue(self.db.conversation(11)['human_mode'])
        self.now+=10;self.expire()
        self.assertEqual(self.db.one('SELECT staff_wait_started_at t FROM tickets')['t'],incoming['date'])

    def test_unseen_incoming_defers_return_until_longpoll_is_processed(self):
        self.api.messages.getHistory.return_value={'items':[self.incoming,self.incoming|dict(conversation_message_id=12,date=self.now)]}
        self.assertFalse(self.expire())
        self.assertTrue(self.db.conversation(11)['human_mode'])
