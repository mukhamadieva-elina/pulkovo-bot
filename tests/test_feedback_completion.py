import json
from test_feedback import FeedbackFixture
from pulkovo.statistics import automation_summary


class CompletionFeedbackTests(FeedbackFixture):
    def button(self,row):
        buttons=[b['action'] for group in json.loads(row['keyboard'])['buttons'] for b in group]
        return next((json.loads(b['payload']) for b in buttons if b['label']=='Оценить помощь'),None)

    def test_button_opens_stars_without_ai_and_vote_closes_session(self):
        answer=self.message();payload=self.button(answer)
        self.assertIsNotNone(payload)
        before=automation_summary(self.db,0,self.now+1)
        self.ai.reset_mock()
        opened=self.message('Оценить помощь',payload=payload)
        self.assertEqual(opened['outcome'],'feedback_open')
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('5 ⭐',payload=self.payload())
        self.assertEqual(self.db.one('SELECT closure_reason FROM dialogue_sessions')['closure_reason'],'rating')
        self.assertEqual(automation_summary(self.db,0,self.now+1),before)
        self.ai.route.assert_not_called()
        self.assertFalse(self.service.deliver(self.transport,self.engine))

    def test_silence_never_triggers_invitation(self):
        self.message()
        for seconds in (1,3600,7200,86400):
            self.now+=seconds
            self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertIsNone(self.survey()['attempted_at'])

    def test_standalone_completion_phrases_and_substantive_followup(self):
        for text in ('Понятно','Все ясно!','теперь все понятно','Вопросов больше нет'):
            self.message();self.ai.reset_mock()
            self.message(text)
            self.assertEqual(self.survey()['due_at'],self.now)
            self.assertIsNotNone(self.survey()['completion_request_id'])
            self.ai.route.assert_not_called()
            self.now+=61
        self.message('Спасибо, а сколько стоит парковка?')
        self.ai.route.assert_called_once()
        self.assertIsNone(self.survey()['completion_request_id'])
        self.assertFalse(self.service.deliver(self.transport,self.engine))

    def test_forged_foreign_and_superseded_buttons_do_not_open_survey(self):
        old=self.button(self.message())
        self.assertFalse(self.service.open(22,old['token']))
        self.assertFalse(self.service.open(11,'forged'))
        self.message()
        self.message('Оценить помощь',payload=old)
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertIsNone(self.survey()['attempted_at'])

    def test_no_button_on_clarification_or_after_handoff(self):
        answer=self.message();payload=self.button(answer)
        self.assertIsNone(self.button(self.message('Уточните',outcome='clarify')))
        self.message('/оператор')
        self.message('Оценить помощь',payload=payload)
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertTrue(self.db.conversation(11)['human_mode'])

    def test_new_question_disarms_invitation_and_old_vote_cannot_close_it(self):
        self.message();self.message('Спасибо')
        self.message('Еще вопрос')
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertIsNone(self.survey()['completion_request_id'])
        self.message('Спасибо');self.assertTrue(self.service.deliver(self.transport,self.engine))
        survey=self.survey()
        self.message('А другой вопрос?')
        self.service.vote(11,self.payload(survey))
        self.assertIsNone(self.db.one('SELECT closed_at FROM dialogue_sessions')['closed_at'])
