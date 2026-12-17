import json
from unittest.mock import patch

from bot import VKTransport
from pulkovo.feedback import CONFIRMATION_QUESTION
from pulkovo.operator import OperatorInbox
from test_feedback import FeedbackFixture


class FeedbackKeyboardTests(FeedbackFixture):
    def sent_prompt(self):
        self.message()
        self.engine.deliver(self.transport)
        return self.db.one("SELECT * FROM requests WHERE outcome='feedback_prompt' ORDER BY id DESC LIMIT 1")

    def transport_for_test(self):
        with patch('bot.vk_session'):
            transport=VKTransport(self.cfg,self.db)
        transport.api.messages.send.return_value=900
        transport.api.messages.edit.return_value=1
        return transport

    def test_followup_keeps_prompt_and_clears_keyboard_with_next_answer(self):
        prompt=self.sent_prompt()
        keys=json.loads(prompt['keyboard'])
        self.assertFalse(keys['inline']);self.assertTrue(keys['one_time'])
        self.message('Сколько стоит парковка?',deliver=False)
        transport=self.transport_for_test()
        self.engine.deliver(transport)
        transport.api.messages.delete.assert_not_called()
        self.assertEqual(json.loads(transport.api.messages.send.call_args.kwargs['keyboard'])['buttons'],[])
        messages=OperatorInbox(self.db).timeline(11)
        self.assertTrue(any(m['text']==CONFIRMATION_QUESTION and not m.get('vk_deleted') for m in messages))
        self.assertEqual(self.db.one('SELECT status FROM requests WHERE id=?',(prompt['id'],))['status'],'sent')
        self.assertIsNotNone(self.db.one('SELECT keyboard_cleared_at FROM feedback_prompts')['keyboard_cleared_at'])

    def test_click_preserves_question_and_feedback_result(self):
        prompt=self.sent_prompt()
        button=json.loads(prompt['keyboard'])['buttons'][0][0]['action']
        ident=self.receive('Да',json.loads(button['payload']))
        self.engine.process(self.engine.claim())
        self.assertEqual(self.db.one('SELECT outcome FROM requests WHERE id=?',(ident,))['outcome'],'feedback_confirmation_yes')
        self.assertEqual(self.survey()['helpfulness'],'yes')
        self.assertTrue(any(m['text']==CONFIRMATION_QUESTION and not m.get('vk_deleted') for m in OperatorInbox(self.db).timeline(11)))

    def test_inline_answer_clears_reply_keyboard_then_restores_links(self):
        self.sent_prompt()
        transport=self.transport_for_test();api=transport.api
        keyboard=json.dumps({'inline':True,'buttons':[[{'action':{'type':'open_link','label':'Схема','link':'https://example.org/'}}]]})
        self.assertEqual(transport.send(11,'Схема: https://example.org/',keyboard,456),900)
        self.assertEqual(json.loads(api.messages.send.call_args.kwargs['keyboard'])['buttons'],[])
        self.assertEqual(api.messages.edit.call_args.kwargs['keyboard'],keyboard)
        api.messages.delete.assert_not_called()
        api.messages.edit.reset_mock()
        transport.send(11,'Схема: https://example.org/',keyboard,457)
        api.messages.edit.assert_not_called()

    def test_inline_edit_failure_does_not_fail_delivered_answer(self):
        self.sent_prompt()
        transport=self.transport_for_test()
        transport.api.messages.edit.side_effect=RuntimeError('network')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(transport.send(11,'https://example.org/',json.dumps({'inline':True,'buttons':[]}),456),900)
        transport.api.messages.delete.assert_not_called()

    def test_queued_unsent_prompt_still_cancelled_on_followup(self):
        self.message();self.receive('Продолжение')
        self.assertEqual(self.db.one("SELECT status FROM requests WHERE outcome='feedback_prompt'")['status'],'cancelled')
        self.assertEqual(self.db.all('SELECT * FROM feedback_prompts'),[])
