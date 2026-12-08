import json
from unittest.mock import Mock, patch

import requests

from pulkovo.ai import AIError, AccessStopped, GigaChat
from pulkovo.flight_intent import flight_input
from pulkovo.statistics import automation_summary
from test_feedback import FeedbackFixture


class ProcessingErrorTests(FeedbackFixture):
    def test_temporary_failure_keeps_bot_control_and_next_question_works(self):
        self.ai.route.side_effect = AIError('secret token and private text', code='http_error',
            stage='completion', http_status=503, retryable=True,
            usage={'prompt_tokens':120,'completion_tokens':20})
        with self.assertLogs('pulkovo.diagnostics',level='ERROR') as logs:
            row = self.message()
        self.assertEqual(row['outcome'],'processing_unavailable')
        self.assertEqual(row['status'],'sent')
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])
        self.assertEqual((row['prompt_tokens'],row['completion_tokens']),(120,20))
        self.assertNotIn('secret',row['error'] + str(logs.output))
        error = json.loads(row['error'])
        self.assertEqual((error['stage'],error['ai_stage'],error['ai_http_status']),('routing','completion',503))
        self.assertEqual(automation_summary(self.db,0,self.now+1)['total'],0)
        self.assertIsNone(self.survey())
        self.ai.route.side_effect = None
        self.assertEqual(self.message()['outcome'],'answer')

    def test_programming_error_still_notifies_staff_with_safe_diagnostics(self):
        self.ai.route.side_effect = KeyError('private user text')
        with self.assertLogs('pulkovo.diagnostics',level='ERROR'):
            row = self.message()
        self.assertEqual((row['outcome'],row['reason'],row['status']),('handoff','processing_error','sent'))
        self.assertTrue(self.db.conversation(11)['human_mode'])
        self.assertEqual(json.loads(row['error'])['type'],'KeyError')
        self.assertNotIn('private',row['error'])

    def test_revocation_during_failed_request_sends_nothing(self):
        def fail(*args):
            self.db.record_consent(11,11,'revoked','revoke-during-failure')
            raise AIError('timeout',retryable=True)
        self.ai.route.side_effect = fail
        with self.assertLogs('pulkovo.diagnostics',level='ERROR'):
            row = self.message()
        self.assertEqual(row['outcome'],'cancelled')
        self.assertIsNone(row['reply'])
        self.transport.send.assert_not_called()

    def test_broad_delay_question_requests_flight_details_without_kb_or_staff(self):
        self.assertEqual(flight_input('Есть ли задержки сейчас?'),(None,True))
        self.ai.flight_query.return_value = ({},{'prompt_tokens':50,'completion_tokens':5})
        row = self.message('Есть ли задержки сейчас?')
        self.assertEqual(row['reason'],'flight_details_needed')
        self.assertIn('номер рейса',row['reply'])
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.ai.route.assert_not_called()

    def test_cancelled_flight_advice_can_use_kb_without_flight_number(self):
        self.ai.flight_query.return_value = (None,{})
        row = self.message('Мой рейс отменен, что мне делать дальше?')
        self.assertEqual(row['outcome'],'answer')
        self.ai.route.assert_called_once()

    def test_invalid_decisions_record_usage_and_do_not_create_ticket(self):
        invalid = {'choices':[{'message':{'content':'not JSON'}}],
                   'usage':{'prompt_tokens':100,'completion_tokens':10}}
        ai = GigaChat(self.cfg)
        self.engine.ai = ai
        with patch.object(ai,'call',side_effect=[[{'tokens':100}],invalid,invalid]) as call, \
                self.assertLogs('pulkovo.diagnostics',level='ERROR'):
            row = self.message()
        self.assertEqual(call.call_count,3)
        self.assertEqual(row['outcome'],'processing_unavailable')
        self.assertEqual((row['prompt_tokens'],row['completion_tokens']),(200,20))
        self.assertEqual(json.loads(row['error'])['ai_code'],'invalid_decision')
        self.assertEqual(json.loads(row['error'])['ai_validation_type'],'JSONDecodeError')
        self.assertIn('ai_validation_origin',json.loads(row['error']))
        self.assertFalse(self.db.conversation(11)['human_mode'])

    def test_transient_http_error_retries_once_then_succeeds(self):
        ai = GigaChat(self.cfg)
        unavailable = Mock(status_code=503)
        ok = Mock(status_code=200,content=b'{}'); ok.json.return_value = {'ok':True}
        with patch.object(ai,'token',return_value='secret'), \
                patch('pulkovo.ai.requests.request',side_effect=[unavailable,ok]) as send, \
                patch('pulkovo.ai.time.sleep'):
            self.assertEqual(ai._call('POST','/chat/completions',lambda:True),{'ok':True})
        self.assertEqual(send.call_count,2)

    def test_repeated_service_failure_is_bounded_and_classified(self):
        ai = GigaChat(self.cfg)
        with patch.object(ai,'token',return_value='secret'), \
                patch('pulkovo.ai.requests.request',return_value=Mock(status_code=503)) as send, \
                patch('pulkovo.ai.time.sleep'), self.assertRaises(AIError) as caught:
            ai._call('POST','/chat/completions',lambda:True)
        self.assertEqual(send.call_count,2)
        self.assertEqual(caught.exception.http_status,503)
        self.assertTrue(caught.exception.retryable)

    def test_no_retry_after_revocation(self):
        ai = GigaChat(self.cfg)
        with patch.object(ai,'token',return_value='secret'), \
                patch('pulkovo.ai.requests.request',return_value=Mock(status_code=503)) as send, \
                patch('pulkovo.ai.time.sleep'), self.assertRaises(AccessStopped):
            ai._call('POST','/chat/completions',Mock(side_effect=[True,True,False]))
        self.assertEqual(send.call_count,1)

    def test_http_balance_error_is_not_treated_as_temporary(self):
        ai = GigaChat(self.cfg)
        with patch.object(ai,'token',return_value='secret'), \
                patch('pulkovo.ai.requests.request',return_value=Mock(status_code=402)) as send, \
                self.assertRaises(AIError) as caught:
            ai._call('POST','/chat/completions',lambda:True)
        self.assertEqual(send.call_count,1)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.http_status,402)

    def test_network_exception_does_not_leak_url_or_token(self):
        ai = GigaChat(self.cfg)
        with patch.object(ai,'token',return_value='secret'), \
                patch('pulkovo.ai.requests.request',side_effect=requests.Timeout('secret URL')), \
                self.assertRaises(AIError) as caught:
            ai._call('POST','/chat/completions',lambda:True)
        self.assertEqual(caught.exception.code,'network_error')
        self.assertNotIn('secret',str(caught.exception))
