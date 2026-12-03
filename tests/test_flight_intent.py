import json
import unittest
from unittest.mock import patch

from pulkovo.ai import AIError, GigaChat
from pulkovo.flight_intent import flight_input, validate_flight_intent
from pulkovo.protection import Protection
from test_feedback import FeedbackFixture
from test_flight_cities import NOW, board_with, flight


class FlightIntentTests(unittest.TestCase):
    def test_free_language_is_never_used_as_unchecked_city(self):
        previous=dict(number='DP569',date='2026-11-26',direction='departure')
        for text in ('Вчера был такой рейс?', 'А этот вчера был?', 'Он завтра полетит?',
                     'Хочу улететь в Москву', 'Ближайший рейс в Красноярск',
                     'Вчера был необычный рейс?', 'А что с ним?', 'Другой рейс'):
            with self.subTest(text=text):
                self.assertEqual(flight_input(text,previous,now=NOW),(None,True))

    def test_exact_inputs_remain_local_and_topic_switches_leave_flights(self):
        previous=dict(number='DP569',date='2026-11-26',direction='departure')
        for text in ('DP569 сегодня', 'N4 247A завтра', 'а вчера?', 'прилет'):
            query,interpret=flight_input(text,previous,now=NOW)
            self.assertFalse(interpret)
            self.assertIsNotNone(query)
        self.assertEqual(flight_input('Что можно в ручную кладь?',previous,now=NOW),(None,False))
        self.assertEqual(flight_input('Где парковка?',now=NOW),(None,False))

    def test_model_cannot_supply_facts_or_invent_flight_entities(self):
        for query in ({'number':'SU999'}, {'city':'Париж'}, {'date':'2027-01-01'},
                      {'number':'DP569','status':'Регистрация'}, {'direction':'outbound'}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                validate_flight_intent({'intent':'lookup','query':query},'DP569',now=NOW)
        q=validate_flight_intent({'intent':'lookup','query':{'number':'DP569'}},
            'Вчера был такой рейс?',{'number':'DP569'},now=NOW)
        self.assertEqual(q,{'number':'DP569','date':'2026-11-25'})

    def test_city_declension_and_topic_switch_drop_old_number(self):
        query=validate_flight_intent({'intent':'lookup','query':{'city':'Москва','direction':'departure'}},
                                    'Хочу улететь в Москву',now=NOW)
        self.assertEqual(query,{'mode':'city','city':'Москва','direction':'departure'})
        query=validate_flight_intent({'intent':'lookup','query':{'number':'DP569','city':'Красноярск','mode':'city'}},
                                    'А в Красноярск завтра?',{'number':'DP569'},now=NOW)
        self.assertNotIn('number',query)
        self.assertEqual(query['city'],'Красноярск')


class FlightIntentEngineTests(FeedbackFixture):
    def setUp(self):
        super().setUp()
        self.now=NOW
        self.engine.flight_board=board_with(flight('DP 569'),flight('DP 569',offset=-1))

    def test_conversation_continues_flight_and_accounts_for_tokens(self):
        self.message('DP569 сегодня')
        self.ai.flight_query.return_value=(dict(number='DP569',date='2026-11-25',direction='departure'),
                                          {'prompt_tokens':120,'completion_tokens':20})
        row=self.message('Вчера был такой рейс?')
        self.assertEqual(row['outcome'],'answer')
        self.assertEqual(json.loads(row['flight_query'])['number'],'DP569')
        self.assertNotIn('Город: Такой',row['reply'])
        self.assertEqual((row['prompt_tokens'],row['completion_tokens']),(120,20))
        self.assertEqual(self.ai.flight_query.call_args.args[1]['number'],'DP569')
        self.ai.route.assert_not_called()
        row=self.message('а сегодня?')
        self.assertEqual(json.loads(row['flight_query'])['date'],'2026-11-26')
        self.ai.flight_query.assert_called_once()

    def test_topic_switch_routes_to_kb_and_reserves_ai_once(self):
        self.message('DP569 сегодня')
        self.ai.flight_query.return_value=(None,{'prompt_tokens':120,'completion_tokens':8})
        with patch.object(Protection,'reserve_ai',return_value=None) as reserve:
            row=self.message('Где парковка?')
        self.assertEqual(row['card_id'],self.card)
        self.assertEqual(row['prompt_tokens'],120)
        self.assertIsNone(row['flight_query'])
        reserve.assert_called_once()

    def test_interpretation_failure_does_not_invent_city_or_handoff(self):
        self.message('DP569 сегодня')
        self.ai.flight_query.side_effect=AIError('Unavailable')
        row=self.message('Вчера был такой рейс?')
        self.assertEqual(row['outcome'],'clarify')
        self.assertEqual(json.loads(row['flight_query'])['number'],'DP569')
        self.assertFalse(self.db.conversation(11)['human_mode'])
        self.ai.route.assert_not_called()

    def test_no_interpretation_without_consent_or_during_staff_mode(self):
        self.db.record_consent(11,11,'revoked','revoke')
        self.message('Вчера был такой рейс?')
        self.ai.flight_query.assert_not_called()
        self.db.record_consent(11,11,'accepted','new-consent')
        self.message('/оператор')
        self.message('Вчера был такой рейс?')
        self.ai.flight_query.assert_not_called()

    def test_revocation_during_interpretation_cancels_reply(self):
        def interpret(*args):
            self.db.record_consent(11,11,'revoked','revoke-during-ai')
            return dict(mode='city',city='москву'),{}
        self.ai.flight_query.side_effect=interpret
        row=self.message('Хочу улететь в Москву')
        self.assertEqual(row['outcome'],'cancelled')
        self.assertIsNone(row['reply'])

    def test_api_receives_only_question_and_flight_context(self):
        ai=GigaChat(self.cfg)
        response={'choices':[{'message':{'content':json.dumps({'intent':'lookup','query':{'number':'DP569'}})}}],
                  'usage':{'prompt_tokens':120,'completion_tokens':15}}
        with patch.object(ai,'call',return_value=response) as call:
            query,usage=ai.flight_query('Вчера был такой рейс?',{'number':'DP569'})
        self.assertEqual(query,{'number':'DP569','date':'2026-11-25'})
        context=json.loads(call.call_args.kwargs['json']['messages'][1]['content'])
        self.assertEqual(set(context),{'message','previous','today'})
        self.assertEqual(usage['prompt_tokens'],120)
