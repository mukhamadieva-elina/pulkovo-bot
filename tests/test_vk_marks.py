from unittest.mock import Mock, call, patch

import requests

from bot import VKTransport
from pulkovo.db import Database
from pulkovo.operator import OperatorInbox
from pulkovo.vk_marks import ConversationMarkSync
from test_feedback import FeedbackFixture


class ConversationMarkTests(FeedbackFixture):
    def setUp(self):
        super().setUp()
        self.api = Mock()
        self.api.messages.markAsImportantConversation.return_value = 1
        self.sync = ConversationMarkSync(self.db,self.api,123)

    def flag(self):
        return self.db.one('SELECT * FROM vk_conversation_marks WHERE peer_id=11')

    def handoff(self):
        return self.message('/оператор')

    def test_return_to_bot_removes_mark_without_sending_message(self):
        self.handoff()
        self.assertTrue(self.sync.sync_peer(11))
        self.db.resume(11)
        self.assertTrue(self.sync.sync_peer(11))
        self.assertEqual(self.api.messages.markAsImportantConversation.call_args_list,
                         [call(peer_id=11,important=1,group_id=123),call(peer_id=11,important=0,group_id=123)])
        self.api.messages.send.assert_not_called()
        self.api.messages.markAsAnsweredConversation.assert_not_called()
        self.assertFalse(self.sync.sync_peer(11))

    def test_fast_return_does_not_send_obsolete_important_mark(self):
        self.handoff(); self.db.resume(11)
        self.sync.sync_peer(11)
        self.api.messages.markAsImportantConversation.assert_called_once_with(peer_id=11,important=0,group_id=123)

    def test_failed_unmark_is_retried_after_restart(self):
        self.handoff(); self.sync.sync_peer(11); self.db.resume(11)
        self.api.messages.markAsImportantConversation.side_effect = requests.Timeout('secret')
        with self.assertLogs(level='WARNING') as logs:
            self.assertFalse(self.sync.sync_peer(11))
        self.assertNotIn('secret',str(logs.output))
        restarted = ConversationMarkSync(Database(self.db.dsn),self.api,123)
        self.api.reset_mock()
        self.assertFalse(restarted.sync_peer(11))
        self.api.messages.markAsImportantConversation.assert_not_called()
        self.now += 5
        self.api.messages.markAsImportantConversation.side_effect = None
        self.assertTrue(restarted.sync_peer(11))
        self.assertEqual(self.flag()['revision'],self.flag()['applied_revision'])
        self.api.messages.markAsImportantConversation.assert_called_once_with(peer_id=11,important=0,group_id=123)

    def test_state_change_while_request_is_running_remains_pending(self):
        self.handoff()
        def resume(**kwargs):
            self.db.resume(11)
            return 1
        self.api.messages.markAsImportantConversation.side_effect = resume
        self.assertFalse(self.sync.sync_peer(11))
        self.assertNotEqual(self.flag()['revision'],self.flag()['applied_revision'])
        self.api.messages.markAsImportantConversation.side_effect = None
        self.assertTrue(self.sync.sync_peer(11))
        self.api.messages.markAsImportantConversation.assert_called_with(peer_id=11,important=0,group_id=123)

    def test_new_handoff_during_unmark_restores_importance(self):
        self.handoff(); self.db.resume(11)
        def handoff(**kwargs):
            self.handoff()
            return 1
        self.api.messages.markAsImportantConversation.side_effect = handoff
        self.assertFalse(self.sync.sync_peer(11))
        self.api.messages.markAsImportantConversation.side_effect = None
        self.assertTrue(self.sync.sync_peer(11))
        self.api.messages.markAsImportantConversation.assert_called_with(peer_id=11,important=1,group_id=123)

    def test_manual_takeover_and_inactivity_closure_are_synchronized(self):
        self.message()
        self.db.take_dialogue(11,OperatorInbox(self.db).revision(11))
        self.assertEqual(self.flag()['important'],1)
        self.sync.sync_peer(11)
        self.db.staff_replied(11,'staff-1',99,10,self.now,text='Ответ')
        self.assertFalse(self.sync.sync_peer(11))  # Waiting for passenger is still staff mode.
        ticket = self.db.one("SELECT id FROM tickets WHERE status='waiting_user'")
        self.now += 86400
        self.assertTrue(self.db.expire_waiting_ticket(ticket['id']))
        self.sync.sync_peer(11)
        self.api.messages.markAsImportantConversation.assert_called_with(peer_id=11,important=0,group_id=123)

    def test_unrelated_dialogues_and_repeated_updates_are_not_marked(self):
        self.message()
        self.assertIsNone(self.flag())
        self.handoff(); self.sync.sync_peer(11)
        self.db.execute('UPDATE conversations SET human_mode=1,generation=generation+1 WHERE peer_id=11')
        self.assertFalse(self.sync.sync_peer(11))
        self.api.messages.markAsImportantConversation.assert_called_once()

    def test_pending_batch_respects_stop_and_does_not_repeat_success(self):
        self.handoff()
        stop = Mock(); stop.is_set.return_value = True
        self.assertEqual(self.sync.sync_pending(stop),0)
        stop.is_set.return_value = False; stop.wait.return_value = False
        self.assertEqual(self.sync.sync_pending(stop),1)
        self.assertEqual(self.sync.sync_pending(stop),0)

    def test_rejected_return_transaction_does_not_queue_unmark(self):
        self.handoff(); self.sync.sync_peer(11)
        with self.assertRaises(ValueError):
            self.db.resume(11,'stale-revision')
        self.assertFalse(self.sync.sync_peer(11))
        self.assertEqual(self.flag()['important'],1)

    def test_non_success_api_result_is_retried(self):
        self.handoff()
        self.api.messages.markAsImportantConversation.return_value = 0
        with self.assertLogs(level='WARNING'):
            self.assertFalse(self.sync.sync_peer(11))
        self.assertGreater(self.flag()['retry_at'],self.now)

    def test_late_handoff_notification_cannot_restore_importance(self):
        with patch('bot.vk_session') as session:
            transport = VKTransport(self.cfg)
        transport.mark_human(11)
        transport.api.messages.markAsImportantConversation.assert_not_called()
        transport.api.messages.markAsAnsweredConversation.assert_called_once_with(peer_id=11,answered=0)
