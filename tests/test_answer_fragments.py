import json
import unittest
from unittest.mock import patch

from pulkovo.ai import AIError, AccessStopped, GigaChat, validate_decision
from pulkovo.config import Config
from pulkovo.engine import Engine
from pulkovo.routing import answer_fragments, combined_reply, evidence_id, relevant_fragments
from test_feedback import FeedbackFixture
from web_client import authenticated_client


ANSWER = ('Если багаж оформлен только до Пулково, его нужно получить. '
          'Регистрация заканчивается, как правило, за 40 минут до отправления рейса. '
          'Затем пройдите предполетный досмотр.')


def card():
    return dict(id=14, title='Трансферный коридор', topic='Пересадки', conditions='',
                action='answer', rendered_answer=ANSWER)


def decision(source, ids=None):
    return dict(action='answer', answers=[dict(card_id=source['id'], answer_scope='exact',
                evidence_id=evidence_id(source), fragment_ids=[2] if ids is None else ids)])


def result(value):
    return {'choices':[{'message':{'content':json.dumps(value)}}],
            'usage':{'prompt_tokens':100,'completion_tokens':10}}


class FragmentValidationTests(unittest.TestCase):
    def test_ids_only_keep_local_fragment_binding_and_context_check(self):
        c = card()
        ai = GigaChat(Config('postgresql://localhost/unused'))
        pick = {'action':'answer', 'answers':[{'card_id':c['id'], 'fragment_ids':[2]}]}
        with patch.object(ai,'call',side_effect=[result(pick),result({'approved_card_ids':[c['id']]})]) as call:
            d = ai.route('За сколько заканчивается регистрация?', [c])
        self.assertEqual(call.call_count, 2)
        self.assertEqual(d['answers'][0]['evidence_id'], evidence_id(c))
        self.assertEqual(combined_reply([c],d['answers']),answer_fragments(ANSWER)[1]['text'])
        with self.assertRaises(ValueError):
            combined_reply([c | {'rendered_answer':ANSWER.replace('40','50')}], d['answers'])

    def test_retry_uses_only_relevant_cards_and_preserves_history_and_usage(self):
        cards = [card() | {'id':i,'title':'Багаж','rendered_answer':'Условия провоза вещей.'} for i in range(1,13)]
        cards.append(card())
        ai = GigaChat(Config('postgresql://localhost/unused'))
        history = [{'text':'Я лечу завтра','reply':'Чем могу помочь?'}]
        invalid = result({'action':'answer','answers':[{'card_id':999}]})
        valid = result({'action':'answer','answers':[{'card_id':14}]})
        with patch.object(ai,'call',side_effect=[invalid,valid]) as call:
            d = ai.route('Когда заканчивается регистрация?', cards, history)
        self.assertEqual(d['card_id'],14)
        self.assertEqual(d['usage'],{'prompt_tokens':200,'completion_tokens':20})
        retry = call.call_args.kwargs['json']['messages']
        self.assertEqual(retry[2]['content'], history[0]['reply'])
        context = json.loads(retry[-1]['content'])
        self.assertEqual(context['question'],'Когда заканчивается регистрация?')
        self.assertEqual([c['id'] for c in context['cards']], [14])
        self.assertNotIn('Условия провоза вещей.', json.dumps(retry,ensure_ascii=False))

        # A real ID outside the retry catalogue cannot be selected by guessing.
        with patch.object(ai,'call',side_effect=[invalid,result({'action':'answer','answers':[{'card_id':1}]})]) as call:
            with self.assertRaises(AIError) as caught:
                ai.route('Когда заканчивается регистрация?', cards)
        self.assertEqual(call.call_count,2)
        self.assertEqual(caught.exception.code,'invalid_decision')

    def test_search_hints_find_fact_in_answer_despite_unrelated_title(self):
        other=card()|{'id':13,'title':'Регистрация на рейс','rendered_answer':'Зарегистрироваться на рейс можно онлайн. Регистрация производится на третьем этаже.'}
        found=relevant_fragments('За сколько заканчивается регистрация на рейс?',[other,card()])
        self.assertEqual((found[0]['card_id'],found[0]['fragment_id']),(14,2))

    def test_selects_complete_sentence_with_qualifier_not_transfer_instructions(self):
        c=card(); d=validate_decision(json.dumps(decision(c)),[c])
        self.assertEqual(combined_reply([c],d['answers']),answer_fragments(ANSWER)[1]['text'])
        self.assertIn('как правило',combined_reply([c],d['answers']))

    def test_application_determines_scope_without_model_classification(self):
        c=card(); raw=decision(c);raw['answers'][0].pop('answer_scope')
        d=validate_decision(json.dumps(raw),[c])
        self.assertEqual(d['answers'][0]['answer_scope'],'exact')
        self.assertEqual(combined_reply([c],d['answers']),answer_fragments(ANSWER)[1]['text'])

    def test_rejects_nonexistent_reordered_duplicate_and_boolean_fragment_ids(self):
        for ids in ([],[0],[4],[True],['2'],[2,1],[2,2],'2'):
            with self.subTest(ids=ids),self.assertRaises(ValueError):
                validate_decision(json.dumps(decision(card(),ids)),[card()])

    def test_cannot_relabel_specific_rule_as_general_or_extract_staff_card(self):
        for c,scope in ((card(),'general'),(card()|{'action':'handoff'},'exact')):
            d=decision(c);d['answers'][0]['answer_scope']=scope
            with self.assertRaises(ValueError):validate_decision(json.dumps(d),[c])

    def test_changed_source_invalidates_fragment_even_when_index_stays_same(self):
        c=card();d=decision(c)
        changed=c|{'rendered_answer':ANSWER.replace('40','50')}
        with self.assertRaises(ValueError):combined_reply([changed],d['answers'])

    def test_dependent_exception_cannot_be_sent_without_previous_context(self):
        c=card()|{'rendered_answer':'На внутреннем рейсе без багажа подойдет электронный талон. В остальных случаях талон нужно распечатать. Регистрация на третьем этаже.'}
        with self.assertRaises(ValueError):
            validate_decision(json.dumps(decision(c,[2,3])),[c])
        d=validate_decision(json.dumps(decision(c,[1,2])),[c])
        self.assertIn('без багажа',combined_reply([c],d['answers']))
        self.assertIn('В остальных случаях',combined_reply([c],d['answers']))

    def test_decimal_values_links_and_lists_are_preserved(self):
        answer='Объем 0.5 л. Подробнее: https://example.org/rules.pdf\n\nВозьмите:\n- документ;\n- билет.'
        parts=answer_fragments(answer)
        self.assertEqual(len(parts),3)
        self.assertEqual(parts[0]['text'],'Объем 0.5 л.')
        self.assertIn('https://example.org/rules.pdf',parts[1]['text'])
        self.assertIn('- документ;\n- билет.',parts[2]['text'])

    def route(self, verification, source=None):
        c=source or card();ai=GigaChat(Config('postgresql://localhost/unused'))
        with patch.object(ai,'call',side_effect=[result(decision(c)),verification]) as call:
            d=ai.route('За сколько заканчивается регистрация?',[c])
        return c,d,call

    def test_separate_check_approves_excerpt_and_counts_both_calls(self):
        c,d,call=self.route(result({'approved_card_ids':[14]}))
        self.assertEqual(d['answers'][0]['fragment_ids'],[2])
        self.assertEqual(d['usage'],{'prompt_tokens':200,'completion_tokens':20})
        check=json.loads(call.call_args.kwargs['json']['messages'][1]['content'])
        self.assertEqual(check['selections'][0]['full_answer'],ANSWER)
        self.assertEqual(check['selections'][0]['excerpt'],answer_fragments(ANSWER)[1]['text'])

    def test_lost_exception_check_failure_or_unknown_approval_keeps_full_answer(self):
        c=card()|{'rendered_answer':'Услуга доступна только пассажирам бизнес-класса. Услуга бесплатна. Исключение: дополнительные услуги оплачиваются отдельно.'}
        for verification in (result({'approved_card_ids':[]}),result({'approved_card_ids':[999]}),
                             result({'approved_card_ids':'14'}),result('not a decision'),
                             AIError('timeout',retryable=True)):
            with self.subTest(verification=type(verification).__name__):
                source,d,_=self.route(verification,c)
                self.assertNotIn('fragment_ids',d['answers'][0])
                self.assertEqual(combined_reply([source],d['answers']),c['rendered_answer'])

    def test_consent_revocation_during_check_is_not_swallowed(self):
        with self.assertRaises(AccessStopped):self.route(AccessStopped('revoked'))

    def test_irrelevant_full_card_is_reselected_instead_of_sent_as_fallback(self):
        c=card();wrong=card()|{'id':13,'rendered_answer':'Здравствуйте! Зарегистрируйтесь на сайте авиакомпании.'}
        first=decision(wrong);second=decision(c)
        ai=GigaChat(Config('postgresql://localhost/unused'))
        with patch.object(ai,'call',side_effect=[result(first),
                result({'approved_card_ids':[],'irrelevant_card_ids':[13]}),result(second),
                result({'approved_card_ids':[14],'irrelevant_card_ids':[]})]):
            d=ai.route('Когда заканчивается регистрация?',[wrong,c])
        self.assertEqual(d['answers'][0]['card_id'],14)
        self.assertIn('40 минут',combined_reply([c],d['answers']))
        self.assertEqual(d['usage'],{'prompt_tokens':400,'completion_tokens':40})

    def test_whole_card_selection_does_not_add_verification_call(self):
        c=card();d=decision(c);d['answers'][0].pop('fragment_ids')
        ai=GigaChat(Config('postgresql://localhost/unused'))
        with patch.object(ai,'call',return_value=result(d)) as call:
            routed=ai.route('Расскажите о пересадке',[c])
        call.assert_called_once()
        self.assertEqual(combined_reply([c],routed['answers']),ANSWER)


class FragmentDeliveryTests(FeedbackFixture):
    def prepare_excerpt(self):
        c=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        self.db.save_card(c|{'answer':ANSWER},self.card,c['version'])
        c=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        c['rendered_answer']=self.db.render_answer(c)
        self.ai.route.return_value=validate_decision(json.dumps(decision(c)),[c])
        ident=self.receive('За сколько заканчивается регистрация?')
        self.engine.process(self.engine.claim())
        return ident

    def test_excerpt_survives_restart_and_survey_is_still_available(self):
        ident=self.prepare_excerpt()
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(json.loads(row['answer_cards'])[0]['fragment_ids'],[2])
        Engine(self.db,self.ai,self.cfg).deliver(self.transport)
        row=self.db.one('SELECT * FROM requests WHERE id=?',(ident,))
        self.assertEqual(row['status'],'sent')
        self.assertIn('как правило, за 40 минут',row['reply'])
        self.assertNotIn('багаж',row['reply'])
        self.assertIsNotNone(self.survey())

    def test_changed_card_before_send_blocks_old_excerpt(self):
        ident=self.prepare_excerpt()
        c=self.db.one('SELECT * FROM cards WHERE id=?',(self.card,))
        self.db.save_card(c|{'answer':ANSWER.replace('40','50')},self.card,c['version'])
        self.engine.deliver(self.transport)
        self.transport.send.assert_not_called()
        self.assertEqual(self.db.one('SELECT outcome FROM requests WHERE id=?',(ident,))['outcome'],'handoff')

    def test_preview_uses_same_excerpt_as_bot(self):
        self.prepare_excerpt()
        client=authenticated_client(self.cfg,self.db);self.addCleanup(client.close)
        with patch('pulkovo.web.GigaChat',return_value=self.ai):
            response=client.post('/preview',data={'csrf':'test','action':'ai','text':'За сколько заканчивается регистрация?'})
        self.assertIn('как правило, за 40 минут',response.text)
        self.assertNotIn('Если багаж оформлен',response.text)
