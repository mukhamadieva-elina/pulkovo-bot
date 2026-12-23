import json
import unittest
from unittest.mock import patch

from pulkovo.ai import AIError, AccessStopped, GigaChat, validate_decision
from pulkovo.config import Config
from pulkovo.routing import combined_reply
from test_feedback import FeedbackFixture


QUESTION = 'Можно провозить в ручной клади?'
PHOTO = ['Бутылка шампуня, этикетка, ветки растения, PROFESSIONAL SHAMPOO, 300 ml']
LIQUID = dict(id=79, title='Можно провезти в ручной клади жидкость?', topic='Багаж',
              rendered_answer='В ручной клади для жидкостей есть ограничения. Учитывайте объем каждой емкости.',
              action='answer', conditions='')
RAZOR = dict(LIQUID, id=38, title='Кассета для бритья', rendered_answer='Бритвы в ручной клади.')
PARKING = dict(LIQUID, id=91, title='Как оплатить парковку?', topic='Парковки',
               rendered_answer='Ознакомиться со стоимостью и порядком оплаты можно на сайте https://airport.example/parking')
NO_ANSWER = dict(action='handoff', handoff_reason='no_answer')
EMPTY = dict(action='answer', answers=[])


def response(decision):
    return {'choices':[{'message':{'content':json.dumps(decision)}}],
            'usage':{'prompt_tokens':80, 'completion_tokens':10}}


class AnswerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.ai = GigaChat(Config('postgresql://localhost/unused'))
        self.cards = [RAZOR, LIQUID, PARKING]

    def test_single_choice_and_unambiguous_number_formats(self):
        for data in ({'answers':{'card_id':79}}, {'answers':79}, {'answers':['79']},
                     {'answers':[{'card_id':'79'}]}, {'card_id':79,'answers':[]}):
            with self.subTest(data=data):
                result = validate_decision(json.dumps({'action':'answer', **data}), self.cards)
                self.assertEqual(combined_reply(self.cards, result['answers']),LIQUID['rendered_answer'])

    def test_unknown_conflicting_or_unsafe_choices_are_rejected(self):
        for data in ({'answers':[False]}, {'answers':[79.0]}, {'answers':['79 или 38']},
                     {'answers':[999]}, {'answers':[{'card_id':79,'answer_quote':'Выдумка'}]},
                     {'answers':[{'card_id':79,'fragment_ids':[25]}]},
                     {'answers':[79],'handoff_reason':'requires_staff'}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                validate_decision(json.dumps({'action':'answer', **data}), self.cards)

    def test_photo_uses_liquid_rules_on_missing_choice_or_no_match(self):
        for desc in (PHOTO, ['Бутылка, надпись PROFESSIONNEL SHAMPOOING, 300 ml']):
            for decision in (EMPTY, NO_ANSWER):
                with self.subTest(desc=desc, decision=decision), \
                        patch.object(self.ai, 'call', return_value=response(decision)) as call:
                    d = self.ai.route(QUESTION, self.cards, descriptions=desc)
                    self.assertEqual(d['action'], 'answer')
                    self.assertEqual(d['card_id'], LIQUID['id'])
                    self.assertEqual(combined_reply(self.cards, d['answers']), LIQUID['rendered_answer'])
                    self.assertLessEqual(call.call_count,2)
                    self.assertEqual(d['usage']['prompt_tokens'], 80 * call.call_count)

    def test_no_guess_from_ambiguous_keywords_or_special_cases(self):
        for question, descriptions in (
                ('Где купить шампунь в аэропорту?',PHOTO), ('Можно провезти фен в ручной клади?',PHOTO),
                ('Что можно брать в ручную кладь?',[]), ('Можно провезти шампунь в багаже?',[]),
                ('А жидкие лекарства в ручной клади?', PHOTO), (QUESTION,['Прозрачный флакон 300 мл']),
                (QUESTION,['Сухой шампунь в аэрозоле']), ('Сколько стоит парковка и где покурить?',[]),
                ('Сколько стоит парковка для инвалидов?',[])):
            with self.subTest(question=question), patch.object(self.ai,'call',return_value=response(NO_ANSWER)):
                self.assertNotEqual(self.ai.route(question,self.cards,descriptions=descriptions)['action'],'answer')

    def test_recovery_requires_unique_public_unconditional_card(self):
        for cards in ([LIQUID, dict(LIQUID,id=15)], [dict(LIQUID,action='handoff')],
                      [dict(LIQUID,conditions='Для сотрудников')], [dict(LIQUID,status='draft')],
                      [dict(LIQUID,visibility='internal')], [RAZOR]):
            with self.subTest(cards=cards), patch.object(self.ai,'call',return_value=response(NO_ANSWER)):
                self.assertNotEqual(self.ai.route(QUESTION,cards,descriptions=PHOTO)['action'],'answer')

    def test_explicit_staff_handoffs_are_never_overridden(self):
        for reason in ('unsafe','operator_request','unresolved','requires_staff'):
            with patch.object(self.ai, 'call',return_value=response(dict(NO_ANSWER,handoff_reason=reason))) as call:
                self.assertEqual(self.ai.route(QUESTION,self.cards,descriptions=PHOTO)['handoff_reason'],reason)
                call.assert_called_once()

    def test_repeated_empty_selection_clarifies_without_inventing_an_answer(self):
        with patch.object(self.ai,'call',return_value=response(EMPTY)) as call:
            d = self.ai.route('Можно ли взять с собой?',self.cards)
        self.assertEqual(call.call_count,2)
        self.assertEqual(d['action'],'clarify')
        self.assertEqual(d['usage'],{'prompt_tokens':160,'completion_tokens':20})
        self.assertFalse(d['answers'])

    def test_unique_question_or_variant_can_be_recovered_during_outage(self):
        card = dict(RAZOR, title='Где находится медпункт?', question_variants='["Где найти медпункт?"]',
                    rendered_answer='Готовый ответ о медпункте.')
        for question, expected in [('Где найти медпункт?',card), ('Где находится медпункт?',card),
                                   ('Добрый день! Собираюсь приехать в аэропорт на машине, сколько стоит парковка?',PARKING),
                                   ('Могу ли я взять шампунь в ручную кладь?', LIQUID)]:
            with self.subTest(question=question), patch.object(self.ai,'call',side_effect=AIError('timeout',code='network_error',retryable=True)):
                d = self.ai.route(question,self.cards+[card])
                self.assertEqual(d['card_id'],expected['id'])
        with patch.object(self.ai,'call',side_effect=AccessStopped('consent revoked')),self.assertRaises(AccessStopped):
            self.ai.route(QUESTION,self.cards,descriptions=PHOTO)


class PhotoRecoveryFlowTests(FeedbackFixture):
    def test_temporary_photo_failure_requests_text_without_an_operator(self):
        photo = [{'type':'photo','url':'https://example.test/fixture.jpg'}]
        self.ai.describe_image.side_effect = AIError('timeout',code='network_error',retryable=True)
        with patch('pulkovo.engine.download_image',return_value=b'photo'):
            ident = self.engine.receive(11,11,'photo',QUESTION,photo)
            self.engine.process(self.engine.claim())
        row = self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['outcome'],'clarify')
        self.assertIn('фото',row['reply'])
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.conversation(11)['clarification_count'],1)
        self.ai.route.assert_not_called()

    def test_photo_then_question_returns_whole_liquid_card_and_no_ticket(self):
        ident = self.db.save_card(dict(topic=LIQUID['topic'], title=LIQUID['title'],
                                       answer=LIQUID['rendered_answer'], status='published', reviewed=1))
        ai = self.engine.ai = GigaChat(self.cfg)
        photo = [{'type':'photo','url':'https://example.test/fixture.jpg'}]
        with patch('pulkovo.engine.download_image',return_value=b'photo') as download, \
                patch.object(ai,'describe_image',return_value=(PHOTO[0],{'prompt_tokens':5})) as describe, \
                patch.object(ai,'call',return_value=response(EMPTY)) as call:
            self.engine.receive(11,11,'photo','\ufffc\ufffc',photo)
            self.engine.process(self.engine.claim())
            self.engine.deliver(self.transport)
            download.assert_not_called()
            row = self.message(QUESTION)
            describe.assert_called_once()
        self.assertEqual((row['outcome'],row['card_id'],row['status']),('answer',ident,'sent'))
        self.assertEqual(row['reply'],LIQUID['rendered_answer'])
        self.assertEqual(row['prompt_tokens'], 5 + 80*call.call_count)
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.assertEqual(self.db.all('SELECT id FROM tickets'),[])
