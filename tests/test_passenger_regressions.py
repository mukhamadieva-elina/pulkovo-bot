import json
from unittest.mock import patch
from test_feedback import FeedbackFixture
from pulkovo.ai import GigaChat,validate_decision,validate_question
from pulkovo.engine import Engine
from pulkovo.passenger_intents import wants_staff,emergency
from pulkovo.flight_intent import flight_input
from pulkovo.routing import evidence_id
from pulkovo.knowledge_repairs import apply_repairs,digest
from web_client import authenticated_client


class PassengerRegressions(FeedbackFixture):
    def test_parking_price_uses_published_link_with_only_card_id(self):
        url = 'https://airport.example/parking'
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('parking',?,'public','Оплата парковки')", (url,))
        answer = 'Ознакомиться со стоимостью, порядком и местом оплаты можно на сайте аэропорта Пулково: {parking}'
        current = self.db.cards()[0]
        self.db.save_card(current | {'title':'Как оплатить парковку?', 'answer':'Здравствуйте! ' + answer},
                          self.card, current['version'])
        self.engine.ai = GigaChat(self.cfg)
        decision = {'action':'answer', 'answers':[{'card_id':self.card}]}
        result = {'choices':[{'message':{'content':json.dumps(decision)}}]}
        with patch.object(self.engine.ai, 'call', return_value=result) as call:
            row = self.message('Добрый день! Собираюсь приехать в аэропорт на машине, сколько стоит парковка?')
        self.assertEqual((row['outcome'],row['status'],row['card_id']), ('answer','sent',self.card))
        self.assertEqual(row['reply'], self.db.setting('session_intro') + '\n\n' + answer.format(parking=url))
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.all('SELECT id FROM tickets'), [])
        call.assert_called_once()
        messages = call.call_args.kwargs['json']['messages']
        self.assertNotIn('evidence_id', json.dumps(messages))
        self.assertNotIn('answer_quote', messages[0]['content'])

    def selected(self,ids):
        return dict(action='answer',card_id=ids[0],answers=[dict(card_id=i,answer_scope='exact') for i in ids])

    def multi(self):
        second=self.db.save_card(dict(topic='Услуги',title='Зарядка',answer='Телефон можно зарядить на первом этаже.',status='published',reviewed=1))
        self.ai.route.return_value=self.selected([self.card,second])
        ident=self.receive('Где парковка и где зарядить телефон?')
        self.engine.process(self.engine.claim())
        return ident,second

    def test_topic_and_title_are_not_authority_but_quote_still_is(self):
        card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        raw=dict(action='answer',card_id=card['id'],card_title='Совсем другая тема',answer_scope='exact',answer_quote=card['rendered_answer'])
        self.assertEqual(validate_decision(json.dumps(raw),[card])['card_title'],card['title'])
        with self.assertRaises(ValueError):
            validate_decision(json.dumps(raw|{'answer_quote':'Разрешена бесплатная парковка на месяц.'}),[card])

    def test_evidence_identifier_is_bound_to_the_actual_answer(self):
        card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        selection=dict(card_id=card['id'],answer_scope='exact',evidence_id=evidence_id(card))
        raw=dict(action='answer',answers=[selection])
        self.assertEqual(validate_decision(json.dumps(raw),[card])['card_id'],card['id'])
        with self.assertRaises(ValueError):
            validate_decision(json.dumps(raw|{'answers':[selection|{'evidence_id':'forged'}]}),[card])
        with self.assertRaises(ValueError):
            validate_decision(json.dumps(raw|{'answers':[selection|{'answer_quote':'Бесплатная парковка на месяц.'}]}),[card])
        changed=card|{'rendered_answer':'Другой ответ после редактирования'}
        with self.assertRaises(ValueError):validate_decision(json.dumps(raw),[changed])

    def test_optional_analytics_do_not_block_staff_and_reason_is_preserved(self):
        for reason in ('operator_request','requires_staff','unsafe'):
            decision=validate_decision(json.dumps(dict(action='handoff',kind=reason,reason=reason)),[])
            self.assertEqual(decision['handoff_reason'],reason)
        with self.assertRaises(ValueError):validate_decision('{"action":"handoff"}',[])

    def test_factual_preface_is_never_sent_as_a_question(self):
        question='Заказать еду можно через мобильное приложение. Где Вы хотите поесть?'
        self.assertEqual(validate_question(question),'Где Вы хотите поесть?')
        self.assertEqual(validate_question('Ваш вопрос не связан с аэропортом. Есть ли у Вас вопрос об аэропорте?'),'Есть ли у Вас вопрос об аэропорте?')
        self.assertEqual(validate_question('Можете задать вопрос об аэропорте?'),'Можете задать вопрос об аэропорте?')
        for text in ('Доставка доступна через приложение, хотите заказать?', 'Что нужно? Где Вы?', 'Как заказать? Потом установите приложение.'):
            with self.assertRaises(ValueError):validate_question(text)

    def test_multi_answer_survives_restart_and_all_cards_are_recorded(self):
        ident,second=self.multi()
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertIn('Парковка у терминала.',row['reply']);self.assertIn('Телефон можно зарядить',row['reply'])
        self.assertEqual([r['card_id'] for r in json.loads(row['answer_cards'])],[self.card,second])
        Engine(self.db,self.ai,self.cfg).deliver(self.transport)
        self.assertEqual(self.db.one('SELECT status FROM requests WHERE id=?',(ident,))['status'],'sent')

    def test_changed_second_card_blocks_old_multi_answer(self):
        ident,second=self.multi()
        old=self.db.one('SELECT * FROM cards WHERE id=?',(second,))
        self.db.save_card(old|{'answer':'Теперь зарядка на втором этаже.'},second,old['version'])
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.db.one('SELECT outcome FROM requests WHERE id=?',(ident,))['outcome'],'handoff')

    def test_multi_preview_shows_both_cards(self):
        _,second=self.multi()
        client=authenticated_client(self.cfg,self.db);self.addCleanup(client.close)
        with patch('pulkovo.web.GigaChat',return_value=self.ai):
            response=client.post('/preview',data={'csrf':'test','action':'ai','text':'Где парковка и зарядка?'})
        self.assertIn('Парковка у терминала.',response.text);self.assertIn('Телефон можно зарядить',response.text)
        self.assertIn('/cards/'+str(second),response.text)

    def test_sticker_preserves_control_and_pending_feedback(self):
        self.message();survey=self.survey()
        ident=self.engine.receive(11,11,'sticker','',[{'type':'sticker'}])
        self.engine.process(self.engine.claim())
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['outcome'],'attachment_help')
        self.assertEqual(row['reply'],'Чем могу Вам помочь?')
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.survey()['id'],survey['id'])
        self.assertEqual(self.survey()['status'],'pending')

    def test_voice_asks_how_to_help_without_staff(self):
        ident=self.engine.receive(11,11,'voice','',[{'type':'audio_message'}])
        self.engine.process(self.engine.claim())
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['outcome'],'attachment_help');self.assertEqual(row['reply'],'Чем могу Вам помочь?')
        self.assertFalse(self.db.conversation(11)['human_mode']);self.ai.route.assert_not_called()

    def test_bare_photo_always_asks_before_upload_even_with_history(self):
        self.message()
        ident=self.engine.receive(11,11,'photo','',[{'type':'photo','url':'https://sun.userapi.com/test.jpg'}])
        with patch('pulkovo.engine.download_image') as download:
            self.engine.process(self.engine.claim())
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['reason'],'awaiting_photo_question');download.assert_not_called()
        self.ai.describe_image.assert_not_called()

    def test_typed_decline_does_not_repeat_offer_or_send_to_ai(self):
        self.db.record_consent(11,11,'revoked','revoke')
        self.message('Где парковка?');self.ai.reset_mock()
        row=self.message('Не согласен')
        self.assertEqual(row['outcome'],'handoff');self.assertEqual(row['reason'],'consent_declined')
        self.assertEqual(self.db.conversation(11)['consent_state'],'declined');self.ai.route.assert_not_called()

    def test_staff_request_is_local_but_mention_and_negation_are_not(self):
        row=self.message('Хочу поговорить с живым человеком, соедините пожалуйста')
        self.assertEqual(row['reason'],'user_requested_operator');self.ai.route.assert_not_called()
        for text in ('Не хочу поговорить с оператором','Где работает сотрудник?','Сотрудник оскорбил меня','Как заказать сопровождение сотрудником?'):
            self.assertFalse(wants_staff(text))

    def test_urgent_help_before_consent_and_during_staff_mode(self):
        self.db.record_consent(11,11,'revoked','revoke')
        row=self.message('В терминале потерялся мой маленький ребенок, помогите срочно')
        self.assertEqual(row['reason'],'emergency_child');self.assertIn('Не ждите ответа в чате',row['reply'])
        self.assertEqual(row['outcome'],'emergency_guidance')
        self.assertEqual(row['status'],'sent')
        self.assertNotIn('поддержк',row['reply'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.ai.route.assert_not_called()

        self.message('/оператор')
        ticket=self.db.one('SELECT * FROM tickets WHERE peer_id=11')
        row=self.message('Ребенок пропал, помогите')
        self.assertEqual(row['reason'],'emergency_child')
        self.assertEqual(row['status'],'sent')
        self.assertTrue(self.db.conversation(11)['human_mode'])
        self.assertEqual(len(self.db.all('SELECT * FROM tickets')),1)
        self.assertEqual(self.db.one('SELECT * FROM tickets WHERE peer_id=11')['id'],ticket['id'])

    def test_audio_and_video_receive_local_prompt_without_ai(self):
        for kind in ('audio','video','video_message'):
            with self.subTest(kind=kind):
                ident=self.engine.receive(11,11,'media-'+kind,'',[{'type':kind}])
                self.engine.process(self.engine.claim())
                row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
                self.assertEqual(row['reply'],'Чем могу Вам помочь?')
                self.engine.deliver(self.transport)
        self.ai.route.assert_not_called()
        self.ai.describe_image.assert_not_called()
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])

    def test_question_with_video_uses_caption_without_processing_video(self):
        self.ai.route.return_value=self.selected([self.card])
        ident=self.engine.receive(11,11,'caption-video','Где парковка?',[{'type':'video'}])
        self.engine.process(self.engine.claim())
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['outcome'],'answer')
        self.assertIn('Парковка у терминала.',row['reply'])
        self.ai.describe_image.assert_not_called()

    def test_child_guidance_leaves_bot_available_without_rating(self):
        row=self.message('Потеряла ребенка в аэропорту')
        self.assertEqual(row['reply'],'Сразу обратитесь к ближайшему сотруднику аэропорта или на стойку информации '
                         'и сообщите, что потерялся ребенок. Не ждите ответа в чате.')
        self.assertEqual(row['outcome'],'emergency_guidance')
        self.assertFalse(json.loads(row['keyboard'])['buttons'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])
        self.assertIsNone(self.survey())
        self.transport.mark_human.assert_not_called()
        self.ai.route.assert_not_called()
        self.assertEqual(self.message('Где парковка?')['outcome'],'answer')

    def test_child_guidance_delivery_failure_does_not_create_operator_queue(self):
        row=self.message('Потеряла ребенка',deliver=False)
        self.transport.send.side_effect=RuntimeError('VK unavailable')
        for _ in range(3):
            self.engine.deliver(self.transport)
            self.now+=11
        self.assertEqual(self.db.one('SELECT status FROM requests WHERE id=?',(row['id'],))['status'],'failed')
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])

    def test_child_guidance_in_preview_matches_live_reply(self):
        client=authenticated_client(self.cfg,self.db);self.addCleanup(client.close)
        with patch('pulkovo.web.GigaChat') as ai:
            response=client.post('/preview',data={'csrf':'test','action':'ai','text':'Потеряла ребенка в аэропорту'})
        self.assertIn('и сообщите, что потерялся ребенок',response.text)
        self.assertNotIn('Обращение отмечено как срочное и передано',response.text)
        ai.assert_not_called()

    def test_emergency_false_positives(self):
        for text in ('Где пожарный выход?','Как пройти с ребенком?','Ребенок не потерялся'):
            self.assertFalse(emergency(text))

    def test_off_topic_cannot_be_admonished_or_create_staff_work(self):
        for decision in (dict(action='off_topic',kind='other'),dict(action='courtesy',kind='other'),dict(action='handoff',kind='other',handoff_reason='out_of_scope')):
            self.ai.route.return_value=decision
            ident=self.receive('Напиши рецепт борща')
            self.engine.process(self.engine.claim());self.engine.deliver(self.transport)
            row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
            self.assertEqual(row['outcome'],'off_topic')
            self.assertNotIn('вежливее',row['reply']);self.assertFalse(self.db.conversation(11)['human_mode'])

    def test_disruption_advice_does_not_depend_on_model_or_previous_flight(self):
        for text in ('Мой рейс задержали, что делать?','Рейс отменен, что мне делать дальше?'):
            self.assertEqual(flight_input(text,{'number':'SU25'}),(None,False))
        self.assertEqual(flight_input('Рейс задержан, когда вылет?'),(None,True))

    def test_image_observations_do_not_include_model_rules(self):
        ai=GigaChat(self.cfg)
        observations=dict(objects=['Power bank'],visible_text=['74 Wh'],scene=['Согласно правилам его разрешено перевозить'],unclear=False)
        with patch.object(ai,'call',side_effect=[{'id':'test-file'},{'choices':[{'message':{'content':json.dumps(observations)}}],'usage':{}},{}]) as call:
            description,_=ai.describe_image(b'image','Можно взять?')
        self.assertIn('74 Wh',description);self.assertNotIn('разрешено',description)
        self.assertEqual(call.call_args.args[1],'/files/test-file/delete')

    def test_knowledge_repairs_preserve_history_and_later_edits(self):
        row=self.db.cards()[0]
        repair=dict(title=row['title'],old_sha256=digest(row['answer']),answer='Описание парковки: https://airport.example/parking')
        self.assertEqual(apply_repairs(self.db,[repair]),[(self.card,'updated')])
        self.assertEqual(apply_repairs(self.db,[repair]),[(self.card,'already_applied')])
        changed=self.db.cards()[0];self.assertIn('{link_',changed['answer'])
        self.db.save_card(changed|{'answer':'Ответ сотрудника'},self.card,changed['version'])
        self.assertEqual(apply_repairs(self.db,[repair]),[(self.card,'changed_since_review')])
        self.assertEqual(self.db.cards()[0]['answer'],'Ответ сотрудника')
