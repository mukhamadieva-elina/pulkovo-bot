from moderation_support import synthetic_spans
from db_support import database_url
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import Workbook
from pulkovo.ai import AIError, GigaChat, validate_decision
from pulkovo.config import Config
from pulkovo.db import Database
from pulkovo.engine import Engine
from pulkovo.importer import inspect_workbook
from pulkovo.moderation import COURTESY_TEXT
from web_client import authenticated_client


class RoutingTests(unittest.TestCase):
    def setUp(self):
        moderation_patch = patch('pulkovo.moderation.offensive_spans', side_effect=synthetic_spans)
        moderation_patch.start()
        self.addCleanup(moderation_patch.stop)
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.db=Database(database_url(self))
        self.cfg=Config(self.db.dsn,data_directory=Path(folder.name),group_id=123,external_user_data=True,admin_password='test',secret_key='test')
        self.db.set_settings({'consent_version':'v1','consent_ready':'true'})
        self.db.conversation(11);self.db.record_consent(11,11,'accepted','consent')
        self.card=self.db.save_card(dict(topic='Жалобы',title='Мало мест',answer='Зоны ожидания есть на первом и втором этажах.',status='published',reviewed=1))
        self.ai=Mock();self.transport=Mock();self.engine=Engine(self.db,self.ai,self.cfg);self.serial=0

    def decision(self, action='answer', **changes):
        return dict(action=action,card_id=self.card if action=='answer' else None,kind='complaint',tone='negative',question='Сумка была сдана в багаж или осталась в терминале?',**({'answer_scope':'exact'}|changes))

    def message(self,text,decision=None):
        self.serial+=1
        self.ai.route.return_value=decision or self.decision()
        ident=self.engine.receive(11,11,f'event-{self.serial}',text)
        self.engine.process(self.engine.claim())
        return self.db.one('SELECT * FROM requests WHERE id=?',(ident,))

    def test_negative_complaint_with_answer_never_creates_staff_ticket(self):
        row=self.message('Все кресла заняты, где можно сесть 😡')
        self.assertEqual((row['outcome'],row['card_id']),('answer',self.card))
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])
        self.assertFalse(self.db.conversation(11)['human_mode'])

    def test_unclear_complaint_can_clarify(self):
        row=self.message('Потеряла сумку блин',self.decision('clarify'))
        self.assertEqual(row['outcome'],'clarify')
        self.assertIn('Сумка',row['reply'])
        self.assertFalse(self.db.conversation(11)['human_mode'])

    def test_staff_required_card_still_overrides_model(self):
        card=self.db.cards()[0]
        self.db.save_card(card|{'action':'handoff'},self.card,card['version'])
        row=self.message('Нужна помощь')
        self.assertEqual((row['outcome'],row['reason']),('handoff','card_requires_staff'))

    def test_genuine_staff_actions_have_distinct_reasons(self):
        for reason,saved in [('requires_staff','staff_action_required'),('operator_request','user_requested_operator'),('unresolved','answer_not_helpful'),('no_answer','no_matching_answer'),('unsafe','unsafe_request')]:
            with self.subTest(reason=reason):
                row=self.message('Нужна помощь',self.decision('handoff',handoff_reason=reason))
                self.assertEqual((row['outcome'],row['reason']),('handoff',saved))
                self.engine.deliver(self.transport);self.db.resume(11)

    def test_complaint_no_answer_checks_full_catalog_before_handoff(self):
        second=self.db.save_card(dict(topic='Парковка',title='Парковка',answer='Оплата на сайте.',status='published',reviewed=1))
        self.db.set_settings({'search_strategy':'lexical','search_limit':'1'})
        search=Mock();search.select.return_value=[c for c in self.db.cards(True) if c['id']==second]
        self.engine.searches['lexical']=search
        self.ai.route.side_effect=[self.decision('handoff',handoff_reason='no_answer'),self.decision()]
        row=self.message('Все места заняты')
        self.assertEqual(row['outcome'],'answer')
        self.assertEqual(self.ai.route.call_count,2)
        self.assertEqual(len(self.ai.route.call_args_list[1].args[1]),2)

    def test_operator_request_does_not_retry_full_catalog(self):
        self.db.save_card(dict(topic='Еще тема',title='Другое',answer='Другой ответ',status='published',reviewed=1))
        self.db.set_settings({'search_strategy':'lexical','search_limit':'1'})
        row=self.message('Соедините с человеком',self.decision('handoff',handoff_reason='operator_request'))
        self.assertEqual(row['reason'],'user_requested_operator')
        self.ai.route.assert_not_called()

    def test_followup_receives_recent_answer_but_not_feedback_or_staff_messages(self):
        first=self.message('Где можно сесть?');self.engine.deliver(self.transport)
        self.message('А на первом этаже?',self.decision('clarify'))
        self.assertEqual(self.ai.route.call_args.args[2],[{'text':first['text'],'reply':'Зоны ожидания есть на первом и втором этажах.'}])
        self.engine.deliver(self.transport)
        self.db.execute('UPDATE requests SET updated_at=?',(time.time()-1801,))
        self.assertEqual(self.db.history(11),[])

    def test_return_to_bot_does_not_reuse_previous_staff_context(self):
        self.message('Где можно сесть?');self.engine.deliver(self.transport)
        self.assertEqual(len(self.db.history(11)),1)
        self.db.resume(11)
        self.assertEqual(self.db.history(11),[])

    def test_staff_mode_is_not_silently_overridden(self):
        self.message('Нужен сотрудник',self.decision('handoff',handoff_reason='operator_request'))
        self.engine.deliver(self.transport);self.ai.reset_mock()
        row=self.message('Хочу работать в Пулково')
        self.assertEqual(row['outcome'],'human_mode')
        self.ai.route.assert_not_called()

    def test_preview_uses_same_complaint_and_card_action_rules(self):
        client=authenticated_client(self.cfg,self.db);self.addCleanup(client.close)
        with patch('pulkovo.web.GigaChat',return_value=self.ai):
            self.ai.route.return_value=self.decision()
            response=client.post('/preview',data={'csrf':'test','synthetic':'on','action':'ai','text':'Все места заняты'})
        self.assertIn('Зоны ожидания есть',response.text)
        self.assertNotIn('Обращение появится в очереди сотрудника',response.text)

    def test_model_gets_card_action_and_supports_staff_reasons(self):
        ai=GigaChat(self.cfg);card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        for reason in ('requires_staff','unresolved'):
            result={'choices':[{'message':{'content':json.dumps(self.decision('handoff',handoff_reason=reason))}}]}
            with patch.object(ai,'call',side_effect=[[{'tokens':100}],result]) as call:
                self.assertEqual(ai.route('Нужна помощь',[card])['handoff_reason'],reason)
                context=json.loads(call.call_args.kwargs['json']['messages'][1]['content'])
                self.assertEqual(context['cards'][0]['action'],'answer')

    def test_mismatched_id_title_and_quote_retry_before_any_answer(self):
        ai=GigaChat(self.cfg);card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        correct=self.decision()|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        for changes in ({'answer_quote':'Такого утверждения нет в утвержденном ответе.'},{'card_id':999},{'card_title':None,'answer_quote':None},{'answer_scope':None},{'answer_scope':'maybe'}):
            invalid=correct|changes
            def result(value):return {'choices':[{'message':{'content':json.dumps(value)}}],'usage':{'prompt_tokens':100,'completion_tokens':20}}
            with patch.object(ai,'call',side_effect=[[{'tokens':100}],result(invalid),result(correct)]) as call:
                selected=ai.route('Где сесть?',[card])
            self.assertEqual(selected['card_id'],self.card)
            self.assertEqual(selected['usage'],{'prompt_tokens':200,'completion_tokens':40})
            self.assertEqual(call.call_count,3)

    def test_long_exact_quote_is_not_a_reason_to_handoff(self):
        card=self.db.cards()[0]
        card['rendered_answer']='Опубликованный ответ с инструкцией для пассажира. '*10
        decision=self.decision()|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        self.assertEqual(validate_decision(json.dumps(decision),[card])['action'],'answer')

    def test_quote_formatting_does_not_change_facts_or_outgoing_answer(self):
        card=self.db.cards()[0]
        card['rendered_answer']='Не более 3 часов. Подробнее: https://example.org/info/'
        decision=self.decision()|{'card_title':card['title'],'answer_quote':'Не более 3 часов.Подробнее: https://example.org/info'}
        self.assertEqual(validate_decision(json.dumps(decision),[card])['action'],'answer')
        for quote in ('Не более 5 часов. Подробнее: https://example.org/info/', 'Не менее 3 часов. Подробнее: https://example.org/info/'):
            with self.subTest(quote=quote),self.assertRaises(ValueError):
                validate_decision(json.dumps(decision|{'answer_quote':quote}),[card])

    def test_invalid_response_twice_is_bounded(self):
        ai=GigaChat(self.cfg)
        invalid={'choices':[{'message':{'content':'not JSON'}}]}
        with patch.object(ai,'call',side_effect=[[{'tokens':100}],invalid,invalid]) as call:
            with self.assertRaises(AIError):ai.route('Вопрос',[])
        self.assertEqual(call.call_count,3)

    def test_request_intent_label_does_not_mask_real_staff_action(self):
        decision=self.decision('handoff',handoff_reason='requires_staff')|{'kind':'request'}
        normalized=validate_decision(json.dumps(decision),[])
        self.assertEqual((normalized['kind'],normalized['action'],normalized['handoff_reason']),('question','handoff','requires_staff'))

    def test_handoff_preserves_reason_when_model_omits_analytics(self):
        decision=validate_decision(json.dumps({'action':'handoff','card_id':None,'handoff_reason':'requires_staff'}),[])
        self.assertEqual(decision['handoff_reason'],'requires_staff')
        self.assertEqual(decision['kind'],'other')
        self.assertIsNone(decision['tone'])

    def test_verified_answer_does_not_need_analytics_to_be_sent(self):
        card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        raw=json.dumps({'action':'answer','card_id':card['id'],'card_title':card['title'],'answer_quote':card['rendered_answer'],'answer_scope':'exact'})
        result=validate_decision(raw,[card])
        self.assertEqual((result['action'],result['card_id']),('answer',card['id']))
        self.assertIsNone(result['tone'])

    def general_card(self):
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('rules','https://airport.example/rules','public','Правила перевозки')")
        card=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        self.db.save_card(card|{'title':'Общие правила перевозки','answer':'Здравствуйте! Общие правила перевозки вещей: {rules}'},self.card,card['version'])

    def test_general_guidance_is_delivered_with_intro_courtesy_and_link_after_restart(self):
        self.general_card()
        with patch.object(self.db,'needs_session_intro',return_value=True):
            row=self.message('ругательство, можно взять фен в ручную кладь?',self.decision(answer_scope='general'))
        self.assertEqual(row['reason'],'general_guidance')
        self.assertNotIn('Точного ответа',row['reply'])
        self.assertTrue(row['reply'].endswith('Общие правила перевозки вещей: https://airport.example/rules'))
        self.assertIn(COURTESY_TEXT,row['reply'])
        self.assertEqual(row['reply'].count('Здравствуйте!'),1)
        self.assertTrue(json.loads(row['keyboard'])['inline'])
        self.ai.route.assert_called_once()
        Engine(Database(self.db.dsn),self.ai,self.cfg).deliver(self.transport)
        self.assertEqual(self.transport.send.call_args.args[1],row['reply'])
        self.assertEqual(self.db.one('SELECT status FROM requests WHERE id=?',(row['id'],))['status'],'sent')
        self.assertEqual(self.db.all('SELECT * FROM tickets'),[])

    def test_general_guidance_still_rejects_changed_resource(self):
        self.general_card()
        row=self.message('Можно взять фен?',self.decision(answer_scope='general'))
        self.db.execute("UPDATE resources SET value='https://airport.example/new' WHERE key='rules'")
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.db.one('SELECT outcome FROM requests WHERE id=?',(row['id'],))['outcome'],'handoff')
        self.engine.deliver(self.transport)
        self.assertNotIn('https://airport.example/rules',self.transport.send.call_args.args[1])

    def test_general_guidance_preview_shows_only_the_card_answer(self):
        self.general_card()
        client=authenticated_client(self.cfg,self.db);self.addCleanup(client.close)
        self.ai.route.return_value=self.decision(answer_scope='general')
        with patch('pulkovo.web.GigaChat',return_value=self.ai):
            page=client.post('/preview',data={'csrf':'test','synthetic':'on','action':'ai','text':'Можно взять фен?'})
        self.assertNotIn('Точного ответа',page.text)
        self.assertIn('<blockquote>Общие правила перевозки вещей: https://airport.example/rules</blockquote>',page.text)
        self.assertIn('https://airport.example/rules',page.text)
        self.assertNotIn('Обращение появится в очереди сотрудника',page.text)

    def test_exact_answer_has_no_missing_information_notice(self):
        row=self.message('Где можно сесть?')
        self.assertNotIn('Точного ответа',row['reply'])
        self.assertEqual(row['reason'],'')

    def test_general_shortlist_does_not_hide_exact_full_catalog_answer(self):
        general=self.db.save_card(dict(topic='Справка',title='Общие сведения',answer='Общие сведения на сайте.',status='published',reviewed=1))
        self.db.set_settings({'search_strategy':'lexical','search_limit':'1'})
        search=Mock();search.select.return_value=[c for c in self.db.cards(True) if c['id']==general]
        self.engine.searches['lexical']=search
        self.ai.route.side_effect=[self.decision(answer_scope='general')|{'card_id':general},self.decision()]
        row=self.message('Где можно сесть?')
        self.assertEqual(row['card_id'],self.card)
        self.assertEqual(row['reason'],'')
        self.assertEqual(self.ai.route.call_count,2)

    def test_valid_general_selection_uses_one_completion(self):
        self.general_card()
        ai=GigaChat(self.cfg);card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        decision=self.decision(answer_scope='general')|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        response={'choices':[{'message':{'content':json.dumps(decision)}}]}
        with patch.object(ai,'call',side_effect=[[{'tokens':100}],response]) as call:
            result=ai.route('Где отдохнуть с маленьким ребенком?',[card])
        self.assertEqual(result['answer_scope'],'general')
        self.assertEqual(call.call_count,2)  # Token count and one completion.

    def test_narrow_statement_cannot_be_relabelled_as_general_guidance(self):
        card=self.db.cards()[0];card['rendered_answer']='Бритвенные станки не запрещены к провозу в ручной клади.'
        decision=self.decision(answer_scope='general')|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        with self.assertRaisesRegex(ValueError,'не является справочной ссылкой'):
            validate_decision(json.dumps(decision),[card])

    def test_narrow_answer_with_appended_link_is_not_a_general_reference(self):
        card=self.db.cards()[0]
        card['rendered_answer']='Power bank разрешено перевозить только в ручной клади. Подробнее: https://airport.example/rules'
        decision=self.decision(answer_scope='general')|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        with self.assertRaises(ValueError):
            validate_decision(json.dumps(decision),[card])
        self.assertEqual(validate_decision(json.dumps(decision|{'answer_scope':'exact'}),[card])['answer_scope'],'exact')

    def test_followup_is_sent_as_conversation_turns_and_counted_in_token_budget(self):
        self.general_card()
        ai=GigaChat(self.cfg);card=self.db.cards()[0];card['rendered_answer']=self.db.render_answer(card)
        decision=self.decision(answer_scope='general')|{'card_title':card['title'],'answer_quote':card['rendered_answer']}
        response={'choices':[{'message':{'content':json.dumps(decision)}}]}
        history=[{'text':'Можно взять бритвенный станок в ручную кладь?','reply':'Бритвенные станки не запрещены.'}]
        with patch.object(ai,'call',side_effect=[[{'tokens':100}],response]) as call:
            ai.route('А фен можно?',[card],history)
        messages=call.call_args.kwargs['json']['messages']
        self.assertEqual([m['role'] for m in messages],['system','user','assistant','user'])
        self.assertEqual(json.loads(messages[1]['content'])['question'],history[0]['text'])
        self.assertEqual(messages[2]['content'],history[0]['reply'])
        context=json.loads(messages[-1]['content'])
        self.assertEqual(context['question'],'А фен можно?')
        self.assertNotIn('recent_dialogue',context)
        self.assertEqual(call.call_args_list[0].kwargs['json']['input'],[m['content'] for m in messages])


class ComplaintImportMigrationTests(unittest.TestCase):
    def test_new_complaint_import_does_not_force_staff(self):
        for original in (False,True):
            book=Workbook();sheet=book.active
            if original:
                sheet.title='Обновл. таблица';sheet.append([None,'Вопрос','Ответ'])
                sheet.append(['Жалобы',None,None]);sheet.merge_cells('A2:C2')
                sheet.append([None,'Мало мест','Готовый ответ'])
            else:
                sheet.title='База знаний';sheet.append(['Тема','Вопрос','Ответ'])
                sheet.append(['Жалобы','Мало мест','Готовый ответ'])
            data=io.BytesIO();book.save(data)
            cards=inspect_workbook(data.getvalue(),'test.xlsx')
            self.assertEqual(len(cards),1)
            self.assertEqual((cards[0]['action'],cards[0]['status']),('answer','draft'))


if __name__=='__main__':
    unittest.main()
