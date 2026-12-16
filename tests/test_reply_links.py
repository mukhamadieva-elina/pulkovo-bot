import json
import unittest
from unittest.mock import Mock

from pulkovo.keyboards import reply_keyboard
from pulkovo.flights import BoardUnavailable
from test_feedback import FeedbackFixture
from test_flights import NOW, fake_board


def actions(row):
    return [button['action'] for group in json.loads(row['keyboard'])['buttons'] for button in group]


class LinkKeyboardTests(unittest.TestCase):
    def test_links_keep_order_and_names_with_no_duplicates_or_trailing_punctuation(self):
        url='https://pulkovoairport.ru/passengers/map/'
        text=f'Схема ({url}).\nЕще раз: {url}\nТабло: https://pulkovoairport.ru/passengers/departure/'
        result=json.loads(reply_keyboard(text))
        self.assertTrue(result['inline'])
        self.assertFalse(result['one_time'])
        self.assertEqual([row[0]['action'] for row in result['buttons']],[
            {'type':'open_link','label':'Схема аэропорта','link':url},
            {'type':'open_link','label':'Табло вылетов','link':'https://pulkovoairport.ru/passengers/departure/'}])

    def test_public_resource_names_are_used_but_internal_names_are_not_exposed(self):
        public='https://airport.example/map'
        internal='https://airport.example/contact'
        rows=[{'value':public,'label':'Карта терминала','visibility':'public'},
              {'value':internal,'label':'Внутренний контакт','visibility':'internal'}]
        buttons=json.loads(reply_keyboard(public+' '+internal,rows))['buttons']
        self.assertEqual(buttons[0][0]['action']['label'],'Карта терминала')
        self.assertEqual(buttons[1][0]['action']['label'],'Сайт: airport.example')

    def test_limits_are_applied_and_labels_are_never_empty(self):
        urls=[f'https://airport.example/{n}' for n in range(5)]
        rows=[{'value':urls[0],'label':'Очень длинное название '*5,'visibility':'public'},
              {'value':urls[1],'label':'   ','visibility':'public'}]
        buttons=json.loads(reply_keyboard(' '.join(urls),rows))['buttons']
        self.assertEqual(len(buttons),3)
        for row in buttons:
            self.assertTrue(0<len(row[0]['action']['label'])<=40)

    def test_invalid_urls_and_non_links_do_not_create_buttons(self):
        for text in ('Телефон: +7 812 123-45-67', 'https://', 'https://user:pass@example.com',
                     'https://example.com:invalid/a', 'javascript:alert(1)', 'https://example.com/'+'a'*2100):
            with self.subTest(text=text[:50]):
                self.assertIsNone(reply_keyboard(text))

    def test_url_queries_fragments_and_balanced_parentheses_are_preserved(self):
        for url in ('https://airport.example/rules_(full)', 'https://airport.example/?q=a%20b&lang=ru#top'):
            result=json.loads(reply_keyboard(f'Ссылка: {url}'))
            self.assertEqual(result['buttons'][0][0]['action']['link'],url)


class ReplyLinkEngineTests(FeedbackFixture):
    def set_answer(self, answer):
        card=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        self.db.save_card(dict(card,answer=answer),self.card,card['version'])

    def test_card_reply_keeps_text_and_adds_only_links_from_that_answer(self):
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('map','https://airport.example/map','public','Схема аэропорта')")
        self.set_answer('Посмотрите схему: {map}')
        self.db.set_settings({'session_intro':'Приветствие со ссылкой https://airport.example/unrelated'})
        row=self.message()
        self.assertIn('Посмотрите схему: https://airport.example/map',row['reply'])
        self.assertEqual([a for a in actions(row) if a['type']=='open_link'],[{'type':'open_link','label':'Схема аэропорта','link':'https://airport.example/map'}])
        self.assertTrue(json.loads(row['keyboard'])['inline'])
        self.assertEqual(self.transport.send.call_args.args[2],row['keyboard'])
        self.ai.route.assert_called_once()

    def test_resource_changes_update_future_buttons_and_cancel_stale_queued_answer(self):
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('map','https://airport.example/old','public','Старая схема')")
        self.set_answer('Схема: {map}')
        first=self.message()
        self.assertEqual(actions(first)[0]['label'],'Старая схема')
        self.db.execute("UPDATE resources SET value='https://airport.example/new',label='Новая схема' WHERE key='map'")
        second=self.message(deliver=False)
        self.assertEqual(actions(second)[0],{'type':'open_link','label':'Новая схема','link':'https://airport.example/new'})
        self.db.execute("UPDATE resources SET value='https://airport.example/changed' WHERE key='map'")
        self.transport.send.reset_mock()
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        notice=self.db.one('SELECT status,outcome FROM requests WHERE id=?',(second['id'],))
        self.assertEqual((notice['status'],notice['outcome']),('ready','handoff'))
        self.engine.deliver(self.transport)
        self.assertIn(self.db.setting('handoff_text'),self.transport.send.call_args.args[1])
        self.assertNotIn('https://airport.example/new',self.transport.send.call_args.args[1])

    def test_model_clarification_and_plain_answers_do_not_get_extra_actions(self):
        self.assertEqual(actions(self.message()),[])
        self.ai.route.return_value={'action':'clarify','card_id':None,'kind':'question','tone':'neutral',
            'question':'Уточните вопрос https://untrusted.example/'}
        ident=self.receive('Неясный вопрос')
        self.engine.process(self.engine.claim())
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['outcome'],'clarify')
        self.assertEqual(actions(row),[])

    def test_flight_results_and_unavailable_board_have_direct_links_without_ai(self):
        self.now=NOW
        self.engine.flight_board=fake_board(lambda:self.now)
        row=self.message('SU6401 сегодня')
        self.assertEqual([a for a in actions(row) if a['type']=='open_link'],[{'type':'open_link','label':'Табло вылетов','link':'https://pulkovoairport.ru/passengers/departure/'}])
        self.engine.flight_board=Mock()
        self.engine.flight_board.get.side_effect=BoardUnavailable()
        row=self.message('SU2831 сегодня')
        self.assertEqual((row['outcome'],row['reason']),('handoff','flight_unavailable'))
        self.assertIn(self.db.setting('handoff_text'), row['reply'])
        self.assertEqual([action['label'] for action in actions(row)],['Табло вылетов','Табло прилетов'])
        self.ai.route.assert_not_called()

    def test_date_question_and_consent_keep_their_existing_controls(self):
        row=self.message('SU6401')
        self.assertEqual(row['outcome'],'clarify')
        self.assertEqual(actions(row),[])
        self.db.record_consent(11,11,'revoked','revoke')
        row=self.message()
        self.assertEqual([action['label'] for action in actions(row)],['Согласен'])
        self.assertTrue(all(action['type']=='text' for action in actions(row)))
