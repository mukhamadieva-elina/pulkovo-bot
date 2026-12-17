from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from pulkovo.vk_incoming import IncomingSync, receive_message
from test_feedback import FeedbackFixture


class IncomingRecoveryTests(FeedbackFixture):
    def setUp(self):
        super().setUp()
        self.api = Mock()
        self.api.messages.getByConversationMessageId.return_value = {'items':[]}
        self.stop = Mock()
        self.stop.is_set.return_value = False
        self.sync = IncomingSync(self.db, self.engine, self.api)

    def item(self, cmid=1, **values):
        return dict(id=1000+cmid, peer_id=11, from_id=11, conversation_message_id=cmid,
                    date=int(self.now), text='', attachments=[{'type':'video','video':{'processing':1}}]) | values

    def history(self, *items):
        self.api.messages.getHistory.return_value = {'items':list(items)}

    def test_processing_video_is_recovered_and_answered_without_ai(self):
        self.history(self.item())
        self.assertEqual(self.sync.sync_peer(11), 1)
        self.engine.process(self.engine.claim())
        self.engine.deliver(self.transport)
        row = self.db.one('SELECT * FROM requests')
        self.assertEqual(row['reply'], 'Чем могу Вам помочь?')
        self.assertEqual(row['status'], 'sent')
        self.assertEqual(row['event_key'], '123:11:1')
        self.assertEqual(self.ai.mock_calls, [])
        self.assertEqual(IncomingSync(self.db, self.engine, self.api).sync_peer(11), 0)
        self.assertIsNone(receive_message(self.engine, self.item()))
        self.assertEqual(self.db.one('SELECT count(*) n FROM requests')['n'], 1)

    def test_longpoll_and_recovery_race_create_one_request(self):
        item = self.item()
        self.history(item)
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(self.sync.sync_peer, 11), pool.submit(receive_message, self.engine, item)]
            for task in tasks:
                task.result()
        self.assertEqual(self.db.one('SELECT count(*) n FROM requests')['n'], 1)

    def test_checkpoint_survives_restart_before_processing(self):
        self.history(self.item())
        self.sync.sync_peer(11)
        restarted = IncomingSync(self.db, self.engine, self.api)
        self.assertEqual(restarted.sync_peer(11), 0)
        self.assertEqual(self.db.one('SELECT count(*) n FROM requests')['n'], 1)

    def test_operator_control_is_preserved(self):
        self.message('/оператор')
        self.history(self.item(cmid=3))
        self.assertEqual(self.sync.sync_peer(11), 1)
        self.engine.process(self.engine.claim())
        row = self.db.one("SELECT * FROM requests WHERE event_key='123:11:3'")
        self.assertEqual(row['outcome'], 'human_mode')
        self.assertIsNone(row['reply'])
        self.assertTrue(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.ai.mock_calls, [])

    def test_unknown_user_receives_consent_not_ai(self):
        self.history(self.item(peer_id=12, from_id=12))
        self.sync.sync_peer(12)
        self.engine.process(self.engine.claim())
        row = self.db.one("SELECT * FROM requests WHERE peer_id=12")
        self.assertEqual(row['outcome'], 'consent_required')
        self.assertEqual(row['attachments'], '[]')
        self.assertEqual(self.ai.mock_calls, [])

    def test_missed_staff_reply_restores_staff_control_before_video(self):
        self.message()
        self.ai.reset_mock()
        self.history(self.item(5), self.item(4,from_id=-123,admin_author_id=42,
                                           text='Ответ сотрудника',attachments=[]))
        self.assertEqual(self.sync.sync_peer(11), 1)
        self.engine.process(self.engine.claim())
        row = self.db.one("SELECT * FROM requests WHERE event_key='123:11:5'")
        self.assertEqual(row['outcome'], 'human_mode')
        self.assertIsNone(row['reply'])
        self.assertEqual(self.ai.mock_calls, [])

    def test_answered_history_is_not_replayed(self):
        self.history(self.item(3, from_id=-123, text='Ответ', attachments=[]), self.item(2))
        self.assertEqual(self.sync.sync_peer(11), 0)
        self.assertEqual(self.db.all('SELECT * FROM requests'), [])

    def test_only_tail_after_answer_is_recovered_in_order(self):
        self.history(self.item(5), self.item(4), self.item(3, from_id=-123), self.item(2))
        self.assertEqual(self.sync.sync_peer(11), 2)
        self.assertEqual([r['vk_cmid'] for r in self.db.all('SELECT vk_cmid FROM requests ORDER BY id')], [4,5])

    def test_old_messages_and_closed_sessions_are_not_reopened(self):
        self.history(self.item(date=int(self.now-86401)))
        self.assertEqual(self.sync.sync_peer(11), 0)
        self.message()
        self.db.execute("UPDATE dialogue_sessions SET closed_at=?,closure_reason='manual'", (self.now+1,))
        self.history(self.item(3))
        self.assertEqual(self.sync.sync_peer(11), 0)
        self.assertIsNone(self.db.one('SELECT id FROM dialogue_sessions WHERE closed_at IS NULL'))

    def test_api_failure_does_not_advance_checkpoint(self):
        self.api.messages.getHistory.side_effect = RuntimeError('unavailable')
        with self.assertRaises(RuntimeError):
            self.sync.sync_peer(11)
        self.assertEqual(self.db.all('SELECT * FROM vk_incoming_checkpoints'), [])
        self.api.messages.getHistory.side_effect = None
        self.history(self.item())
        self.assertEqual(self.sync.sync_peer(11), 1)

    def test_silently_rate_limited_message_is_not_replayed_by_recovery(self):
        self.db.execute('INSERT INTO protection_buckets VALUES (?,?,?)', ('incoming:11',0,self.now))
        self.db.execute('INSERT INTO protection_events(peer_id,reason,last_at,notice_at) VALUES (?,?,?,?)',
                        (11,'message_rate',self.now,self.now))
        self.history(self.item())
        self.assertEqual(self.sync.sync_peer(11), 0)
        self.now += 60
        self.assertEqual(IncomingSync(self.db,self.engine,self.api).sync_peer(11), 0)
        self.assertEqual(self.db.all('SELECT * FROM requests'), [])

    def test_read_conversations_are_discovered_and_groups_are_skipped(self):
        self.api.messages.getConversations.return_value = {'count':2,'items':[
            {'conversation':{'peer':{'id':11,'type':'user'},'unread_count':0},'last_message':self.item()},
            {'conversation':{'peer':{'id':2000000001,'type':'chat'}},'last_message':self.item(peer_id=2000000001)}]}
        self.history(self.item())
        self.assertEqual(self.sync.sync_recent(self.stop), 1)
        self.api.messages.getConversations.assert_called_once_with(count=100,offset=0,filter='all')
        self.api.messages.getHistory.assert_called_once_with(peer_id=11,count=100,offset=0)
        self.assertEqual(self.sync.sync_recent(self.stop), 0)
        self.assertEqual(self.api.messages.getHistory.call_count, 1)

    def test_missing_cmid_keeps_longpoll_id_fallback(self):
        receive_message(self.engine, self.item(conversation_message_id=None))
        self.assertEqual(self.db.one('SELECT event_key FROM requests')['event_key'], '123:11:1001')

    def test_stop_does_not_mark_unprocessed_messages_as_seen(self):
        self.stop.is_set.return_value = True
        self.assertEqual(self.sync.sync_peer(11,stop=self.stop), 0)
        self.assertEqual(self.db.all('SELECT * FROM vk_incoming_checkpoints'), [])
