import json
from test_feedback import FeedbackFixture
from pulkovo.statistics import automation_summary
from pulkovo.feedback import CONFIRMATION_QUESTION, LEGACY_CONFIRMATION_QUESTION, display_reply
from pulkovo.operator import OperatorInbox


class CompletionFeedbackTests(FeedbackFixture):
    def test_explicit_more_questions_rearms_prompt_only_after_new_answer(self):
        first=self.message()
        self.message('Есть еще вопрос',payload=self.button(first,'Есть еще вопрос'))
        original=self.prompt()['id']
        self.message('Мой рейс задержали',outcome='clarify')
        self.assertEqual(self.prompt()['id'],original)
        self.assertFalse(self.engine.deliver(self.transport))
        self.message('Еще один вопрос о парковке')
        self.assertNotEqual(self.prompt()['id'],original)
        self.engine.deliver(self.transport)
        self.assertEqual(self.transport.send.call_args.args[1],'Удалось ли помочь с Вашим вопросом?')
        repeated=self.prompt()['id']
        self.message('А где въезд?')
        self.assertEqual(self.prompt()['id'],repeated)
        self.assertFalse(self.engine.deliver(self.transport))

    def test_negative_reply_rearms_prompt_after_followup_answer(self):
        first=self.message()
        self.message('Нет',payload=self.button(first,'Нет'))
        old=self.prompt()['id']
        self.message('Уточняю вопрос')
        self.assertNotEqual(self.prompt()['id'],old)
        self.engine.deliver(self.transport)
        self.assertEqual(self.transport.send.call_args.args[1],CONFIRMATION_QUESTION)

    def test_historical_prompt_keeps_original_wording_without_extra_question(self):
        first=self.message()
        keys=first['feedback_keyboard']
        self.assertEqual(display_reply(LEGACY_CONFIRMATION_QUESTION,keys),LEGACY_CONFIRMATION_QUESTION)
        self.assertEqual(display_reply('Прежний ответ.',keys),'Прежний ответ.\n\n'+LEGACY_CONFIRMATION_QUESTION)

    def prompt(self):
        return self.db.one("SELECT * FROM requests WHERE outcome='feedback_prompt' ORDER BY id DESC LIMIT 1")

    def test_followup_cancels_pending_prompt_and_does_not_repeat_it(self):
        first=self.message()
        self.assertEqual(self.prompt()['status'],'ready')
        self.message('Сколько стоит парковка?')
        self.assertEqual(self.prompt()['status'],'cancelled')
        self.assertFalse(self.engine.deliver(self.transport))
        self.assertNotIn(CONFIRMATION_QUESTION,[call.args[1] for call in self.transport.send.call_args_list])

    def test_links_stay_on_answer_and_confirmation_has_only_three_choices(self):
        card=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        self.db.save_card(dict(card,answer='Схема: https://pulkovoairport.ru/map/'),self.card,card['version'])
        answer=self.message()
        actions=[b['action'] for group in json.loads(answer['keyboard'])['buttons'] for b in group]
        self.assertTrue(actions)
        self.assertTrue(all(a['type']=='open_link' for a in actions))
        self.engine.deliver(self.transport)
        keys=json.loads(self.transport.send.call_args.args[2])
        self.assertFalse(keys['inline'])
        self.assertTrue(keys['one_time'])
        self.assertEqual([[b['action']['label'] for b in row] for row in keys['buttons']],[['Да','Нет'],['Есть еще вопрос']])
        self.assertTrue(all(b['action']['type']=='text' for row in keys['buttons'] for b in row))

    def test_history_preflight_cancels_unseen_question(self):
        self.message()
        self.transport.api.messages.getHistory.side_effect=None
        self.transport.api.messages.getHistory.return_value={'items':[dict(peer_id=11,from_id=11,conversation_message_id=999,date=int(self.now),text='Еще вопрос')]}
        self.transport.send.reset_mock()
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.prompt()['status'],'cancelled')

    def test_incoming_during_preflight_cancels_prompt(self):
        self.message()
        def history(**kwargs):
            self.receive('Еще вопрос')
            return self.history(**kwargs)
        self.transport.api.messages.getHistory.side_effect=history
        self.transport.send.reset_mock()
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.prompt()['status'],'cancelled')

    def test_prompt_retry_keeps_random_id_and_never_hands_off(self):
        self.message()
        ident=self.prompt()['random_id']
        self.transport.send.reset_mock()
        self.transport.send.side_effect=RuntimeError('VK unavailable')
        for _ in range(3):
            self.engine.deliver(self.transport)
            self.now+=11
        self.assertEqual({call.args[3] for call in self.transport.send.call_args_list},{ident})
        self.assertEqual(self.prompt()['status'],'failed')
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])

    def test_prompt_sent_before_lost_response_is_not_sent_again(self):
        self.message()
        prompt=self.prompt()
        self.transport.send.side_effect=RuntimeError('lost response')
        self.engine.deliver(self.transport)
        self.now+=11
        self.transport.send.reset_mock()
        self.transport.api.messages.getHistory.side_effect=None
        self.transport.api.messages.getHistory.return_value={'items':[dict(peer_id=11,from_id=-123,date=int(self.now)-11,id=999,payload=json.dumps({'pulkovo_bot':prompt['random_id']}))]}
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.prompt()['status'],'sent')

    def test_no_delayed_prompt_after_restart(self):
        self.message()
        self.now+=61
        self.transport.send.reset_mock()
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.prompt()['status'],'cancelled')

    def test_queued_prompt_is_not_shown_in_admin_as_sent(self):
        self.message()
        self.assertFalse(any(m['text']==CONFIRMATION_QUESTION for m in OperatorInbox(self.db).timeline(11)))

    def button(self,row,label='Да'):
        if row.get('feedback_keyboard'):
            prompt=self.db.one('SELECT r.* FROM feedback_surveys f JOIN requests r ON r.id=f.prompt_request_id WHERE f.request_id=?',(row['id'],))
            if not prompt:
                return None
            if prompt['status']=='ready':
                self.engine.deliver(self.transport)
            row=prompt
        buttons=[b['action'] for group in json.loads(row['keyboard'])['buttons'] for b in group]
        return next((json.loads(b['payload']) for b in buttons if b['label']==label),None)

    def test_button_opens_stars_without_ai_and_vote_closes_session(self):
        answer=self.message();payload=self.button(answer)
        self.assertIsNotNone(payload)
        before=automation_summary(self.db,0,self.now+1)
        self.ai.reset_mock()
        opened=self.message('Да',payload=payload)
        self.assertEqual(opened['outcome'],'feedback_confirmation_yes')
        self.assertEqual(self.survey()['helpfulness'],'yes')
        self.assertIsNone(self.survey()['rating_stars'])
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('5 ⭐',payload=self.payload())
        self.assertEqual(self.db.one('SELECT closure_reason FROM dialogue_sessions')['closure_reason'],'rating')
        self.assertEqual(automation_summary(self.db,0,self.now+1),before)
        self.ai.route.assert_not_called()
        self.assertFalse(self.service.deliver(self.transport,self.engine))

    def test_confirmation_is_shown_once_and_does_not_change_knowledge_answer(self):
        first=self.message()
        self.assertEqual(self.transport.send.call_args.args[1],first['reply'])
        self.assertNotIn(CONFIRMATION_QUESTION,first['reply'])
        self.assertFalse(json.loads(first['keyboard'])['buttons'])
        self.engine.deliver(self.transport)
        self.assertEqual(self.transport.send.call_count,2)
        self.assertEqual(self.transport.send.call_args.args[1],CONFIRMATION_QUESTION)
        self.assertEqual([[b['action']['label'] for b in row] for row in json.loads(self.transport.send.call_args.args[2])['buttons']],
                         [['Да','Нет'],['Есть еще вопрос']])
        item=next(m for m in OperatorInbox(self.db).timeline(11) if m['id']==f"bot-{first['id']}")
        self.assertEqual(item['text'],first['reply'])
        prompts=[m for m in OperatorInbox(self.db).timeline(11) if m['text']==CONFIRMATION_QUESTION]
        self.assertEqual(len(prompts),1)
        second=self.message('Еще вопрос')
        self.assertNotIn(CONFIRMATION_QUESTION,self.transport.send.call_args.args[1])
        self.assertIsNone(self.button(second,'Оценить помощь'))
        self.assertFalse(self.engine.deliver(self.transport))

    def test_no_keeps_session_open_without_rating_or_operator(self):
        first=self.message(); survey=self.survey()
        self.ai.reset_mock()
        row=self.message('Нет',payload=self.button(first,'Нет'))
        self.assertEqual(row['outcome'],'feedback_confirmation_no')
        self.assertIn('непонятным или нерешенным',row['reply'])
        self.assertEqual(self.survey()['helpfulness'],'no')
        self.assertIsNone(self.survey()['rating_stars'])
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertIsNone(self.db.one('SELECT closed_at FROM dialogue_sessions')['closed_at'])
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])
        self.ai.route.assert_not_called()
        next_answer=self.message('А где въезд на парковку?')
        self.assertEqual(first['session_id'],next_answer['session_id'])
        self.assertNotEqual(survey['id'],self.survey()['id'])
        self.assertNotIn(CONFIRMATION_QUESTION,self.transport.send.call_args.args[1])

    def test_more_questions_is_distinct_from_negative_feedback(self):
        first=self.message()
        row=self.message('Есть еще вопрос',payload=self.button(first,'Есть еще вопрос'))
        self.assertEqual(row['outcome'],'feedback_confirmation_more')
        self.assertEqual(row['reply'],'Чем еще могу помочь?')
        self.assertEqual(self.survey()['helpfulness'],'more')
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.assertIsNone(self.survey()['rating_stars'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])

    def test_negative_confirmation_can_be_rated_without_positive_choice(self):
        answer=self.message()
        negative=self.message('Нет',payload=self.button(answer,'Нет'))
        survey=self.survey()
        self.assertIsNone(survey['completion_request_id'])
        self.assertFalse(self.service.deliver(self.transport,self.engine))
        self.message('Оценить помощь',payload=self.button(negative,'Оценить помощь'))
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('1 ⭐',payload=self.payload(rating=1))
        self.assertEqual(self.survey()['helpfulness'],'no')
        self.assertEqual(self.survey()['rating_stars'],1)

    def test_repeated_confirmation_and_foreign_buttons_do_not_change_choice(self):
        first=self.message(); payload=self.button(first)
        self.assertEqual(self.service.respond(22,payload['token'],'yes'),'unavailable')
        self.assertEqual(self.service.respond(11,'forged','yes'),'unavailable')
        self.assertEqual(self.service.respond(11,payload['token'],'other'),'unavailable')
        self.message('Да',payload=payload)
        duplicate=self.message('Нет',payload=self.button(first,'Нет'))
        self.assertEqual(duplicate['outcome'],'feedback_confirmation_duplicate')
        self.assertIsNone(duplicate['reply'])
        self.assertEqual(self.survey()['helpfulness'],'yes')
        self.assertTrue(self.service.deliver(self.transport,self.engine))

    def test_yes_in_new_session_bypasses_automatic_invitation_cooldown(self):
        first=self.message()
        self.message('Да',payload=self.button(first))
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('5 ⭐',payload=self.payload())
        self.now+=15
        second=self.message()
        self.message('Да',payload=self.button(second))
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.assertNotEqual(first['session_id'],second['session_id'])

    def test_staff_reply_cancels_pending_continuation_acknowledgement(self):
        first=self.message()
        row=self.message('Нет',payload=self.button(first,'Нет'),deliver=False)
        self.db.staff_replied(11,'staff',99,999,self.now,text='Поможем')
        self.transport.send.reset_mock()
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.db.one('SELECT status FROM requests WHERE id=?',(row['id'],))['status'],'cancelled')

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

    def test_foreign_buttons_are_rejected_but_previous_answer_button_stays_valid(self):
        old=self.button(self.message())
        self.assertFalse(self.service.open(22,old['token']))
        self.assertFalse(self.service.open(11,'forged'))
        self.message()
        self.message('Да',payload=old)
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.assertEqual(self.survey()['helpfulness'],'yes')

    def test_rating_button_after_no_survives_more_answers_in_same_session(self):
        first=self.message()
        negative=self.message('Нет',payload=self.button(first,'Нет'))
        old_survey=self.survey()
        manual=self.button(negative,'Оценить помощь')
        latest=self.message('Где находится бизнес зал?')
        opened=self.message('Оценить помощь',payload=manual)
        self.assertEqual(opened['outcome'],'feedback_open')
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.assertEqual(self.survey()['request_id'],latest['id'])
        self.message('2 ⭐',payload=self.payload(rating=2))
        self.assertEqual(self.survey()['rating_stars'],2)
        self.assertEqual(self.db.one('SELECT helpfulness FROM feedback_surveys WHERE id=?',(old_survey['id'],))['helpfulness'],'no')
        self.assertEqual(self.db.one('SELECT closure_reason FROM dialogue_sessions')['closure_reason'],'rating')

    def test_manual_rating_after_greeting_is_available(self):
        first=self.message();old=self.button(first)
        self.message('Здравствуйте')
        self.assertTrue(self.service.open(11,old['token']))
        self.assertTrue(self.service.deliver(self.transport,self.engine))

    def test_manual_rating_after_clarification_is_available(self):
        first=self.message();old=self.button(first)
        self.message('Не поняла ответ',outcome='clarify')
        self.assertTrue(self.service.open(11,old['token']))
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('1 ⭐',payload=self.payload(rating=1))
        self.assertEqual(self.survey()['rating_stars'],1)

    def test_old_session_button_does_not_rate_new_session_and_explains_it(self):
        first=self.message();old=self.button(first)
        self.message('Да',payload=old)
        self.assertTrue(self.service.deliver(self.transport,self.engine))
        self.message('5 ⭐',payload=self.payload())
        self.now+=15
        self.message('Новый вопрос')
        response=self.message('Оценить помощь',payload={'action':'feedback_open','token':old['token']})
        self.assertEqual(response['outcome'],'feedback_unavailable')
        self.assertIn('уже завершена',response['reply'])
        self.assertIsNone(self.survey()['rating_stars'])
        self.assertFalse(self.service.deliver(self.transport,self.engine))

    def test_button_waits_for_current_answer_instead_of_rating_pending_work(self):
        first=self.message();old=self.button(first)
        self.receive('Еще вопрос')
        self.assertFalse(self.service.open(11,old['token']))
        self.assertIn('дождитесь ответа',self.service.button_notice(11,old['token']))
        self.assertFalse(self.service.deliver(self.transport,self.engine))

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
