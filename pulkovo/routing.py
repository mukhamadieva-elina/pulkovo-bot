"""Routing decisions shared by VK processing and the admin preview."""

import json
import re
import math
from collections import Counter

from .dialogue_rules import without_opening_greeting
from .keyboards import link_buttons

def supports_general_guidance(card):
    # Only a standalone reference, not a narrow factual answer with an appended
    # link (e.g. power-bank restrictions followed by the general rules URL).
    answer=without_opening_greeting(card['rendered_answer'])
    links=link_buttons(answer)
    if card.get('action','answer') != 'answer' or not links:
        return False
    for row in links:
        answer=answer.replace(row[0]['action']['link'],'[ссылка]')
    sentences=[part for part in re.split(r'[.!?]+(?:\s|$)',answer) if part.strip()]
    return (len(sentences)==1
            and bool(re.search(r'ознаком|подробн|информаци|общие правила|схем|перечень',answer,re.I))
            and not re.search(r'разреш|запрещ|допуска|нельзя',answer,re.I))


def card_reply(answer, scope='exact'):
    if scope == 'general':
        return without_opening_greeting(answer)
    return answer

STAFF_REASONS = {'operator_request', 'requires_staff', 'unresolved', 'unsafe', 'out_of_scope', 'complaint'}


def handoff_reason(decision, card=None):
    if card and card['action'] == 'handoff' and decision['action'] == 'answer':
        return 'card_requires_staff'
    if decision['action'] != 'handoff':
        return ''
    return {
        'operator_request': 'user_requested_operator',
        'requires_staff': 'staff_action_required',
        'unresolved': 'answer_not_helpful',
        'unsafe': 'unsafe_request',
        'out_of_scope': 'out_of_scope',
        'complaint': 'complaint',
    }.get(decision.get('handoff_reason'), 'no_matching_answer')


def needs_full_catalog(decision):
    # A shortlist may omit an exact answer even if it contains general guidance.
    return (decision['action'] == 'handoff' and decision.get('handoff_reason') not in STAFF_REASONS
            or decision['action'] == 'answer' and any(s.get('answer_scope')=='general' for s in selections(decision)))


def selections(decision):
    if decision.get('action')!='answer':
        return []
    return decision.get('answers') or [dict(card_id=decision.get('card_id'),answer_scope=decision.get('answer_scope','exact'))]


def selected_cards(decision, cards):
    by_id={c['id']:c for c in cards}
    return [by_id[s['card_id']] for s in selections(decision) if s['card_id'] in by_id]


def combined_reply(cards, selected):
    """Only published text, never model-generated prose; no repeated salutations."""
    by_id={c['id']:c for c in cards}
    parts=[card_reply(selected_text(by_id[s['card_id']],s),s.get('answer_scope','exact')) for s in selected]
    return '\n\n'.join(without_opening_greeting(p) if len(parts)>1 else p for p in parts)


def answer_fragments(answer):
    """Complete source sentences/paragraphs; never split numbers or URL components."""
    parts=re.split(r'(?<=[.!?])\s+(?=[А-ЯЁA-Z«])|\n[ \t]*\n',answer.strip())
    return [dict(id=i+1,text=part.strip()) for i,part in enumerate(p for p in parts if p.strip())]


def relevant_fragments(question, cards, limit=8):
    """Navigation hints from answer bodies, not authority to send an answer."""
    rows=[dict(card_id=c['id'],fragment_id=f['id'],text=f['text'])
          for c in cards for f in answer_fragments(c['rendered_answer'])]
    return _rank_matches(question, rows, limit)


def retry_cards(question, cards, limit=8):
    """Narrow a failed selection by question and answer content, never by topic alone."""
    if len(cards) <= limit:
        return cards
    rows = []
    for card in cards:
        variants = json.loads(card.get('question_variants', '[]'))
        text = ' '.join([card['title'], *variants, without_opening_greeting(card['rendered_answer'])])
        rows.append({'card':card, 'text':text})
    matches = _rank_matches(without_opening_greeting(question), rows, limit)
    # Short follow-ups may have no useful words in common with the catalogue.
    return [row['card'] for row in matches] or cards


def _plain(text):
    text = without_opening_greeting(text).casefold().replace('ё','е')
    return ' '.join(re.findall(r'[а-яa-z0-9]+', text))


def _liquids_question(question, descriptions):
    """A bare cabin question needs a clearly identified item, not just a volume."""
    if not re.search(r'\bручн(?:ую|ой|ая) клад[ьи]\b', question):
        return False
    item = r'\b(?:шампун[ьяюеи]|шампунем|shampoo(?:ing)?|жидкост[ьи]|гель для душа)\b'
    details = ' '.join([question, *descriptions])
    if len(descriptions) > 1 or re.search(
            r'\b(?:сух\w*|dry|аэрозол\w*|спре[йя]|лекарств\w*|медицин\w*|детск\w*|'
            r'питан\w*|алкогол\w*|duty|таблет\w*|баллон\w*)\b', details, re.I):
        return False
    if not re.search(item, details, re.I):
        return False
    # Do not let the label of an incidental object override a different caption.
    remaining = re.sub(item, '', question)
    remaining = re.sub(r'\b(?:можно|ли|могу|я|нам|мне|это|этот|такой|его|в|с|собой|'
                       r'взять|брать|провозить|перевозить|провезти|перевезти|брать|везти|'
                       r'ручную|ручной|ручная|кладь|клади|флакон|бутылку|объемом|мл|ml|[0-9]+)\b', '', remaining)
    return not remaining.strip()


def fallback_card(text, cards, descriptions=()):
    """Only recover a unique, unconditional answer. Search rank alone cannot authorize it."""
    question = _plain(text)
    if not question or text.count('?') > 1:
        return None
    matches = [c for c in cards if not descriptions and question in {
        _plain(v) for v in [c['title'], *json.loads(c.get('question_variants','[]'))]}]
    if not matches and _liquids_question(question, descriptions):
        matches = [c for c in cards if re.search(r'\bжидкост[ьи]\b', c['title'], re.I)
                   and re.search(r'ручн\w+ клад', c['rendered_answer'], re.I)
                   and re.search(r'\bжидкост', c['rendered_answer'], re.I)]
    if not matches and not descriptions and re.fullmatch(
            r'(?:(?:собираюсь |планирую )?приехать (?:в аэропорт )?на (?:машине|автомобиле) )?'
            r'(?:сколько стоит парковка|стоимость парковки|какая стоимость парковки|тарифы на парковку)'
            r'(?: в (?:аэропорту|пулково))?', question):
        matches = [c for c in cards if 'парковк' in c['title'].casefold()
                   and 'стоимост' in c['rendered_answer'].casefold() and supports_general_guidance(c)]
    if len(matches) != 1:
        return None
    card = matches[0]
    if (card.get('action','answer') == 'answer' and not card.get('conditions','').strip()
            and card.get('status','published') == 'published' and card.get('visibility','public') == 'public'
            and card['rendered_answer'].strip()):
        return card
    return None


def _rank_matches(question, rows, limit):
    def terms(value):
        return {word[:5] for word in re.findall(r'[а-яa-z0-9]+',value.casefold().replace('ё','е')) if len(word)>3}
    query=terms(question)
    tokens=[terms(r['text']) for r in rows]
    counts=Counter(t for row in tokens for t in row)
    scored=[(sum(math.log1p(len(rows)/counts[t]) for t in query & ts)/math.sqrt(max(1,len(ts))),r)
            for r,ts in zip(rows,tokens) if query & ts]
    return [r for _,r in sorted(scored,key=lambda item:item[0],reverse=True)[:limit]]


def selected_text(card, selection):
    ids=selection.get('fragment_ids')
    if ids is None:
        return card['rendered_answer']
    fragments=answer_fragments(card['rendered_answer'])
    if (selection.get('answer_scope')!='exact' or card.get('action','answer')!='answer'
            or selection.get('evidence_id')!=evidence_id(card)
            or not isinstance(ids,list) or not ids
            or any(type(i) is not int or i<1 or i>len(fragments) for i in ids)
            or ids!=sorted(set(ids))):
        raise ValueError('Укажи fragment_ids из answer по порядку без повторов. Для справочных ссылок и передачи сотруднику выбери карточку целиком.')
    for i in ids:
        if i>1 and i-1 not in ids and re.match(
                r'^(?:в (?:остальных|других) случаях|в (?:этом|таком) случае|иначе|тогда|он[аи]?\b|они\b|это\b)',
                fragments[i-1]['text'],re.I):
            raise ValueError('Фрагмент '+str(i)+' ссылается на предыдущий контекст. Включи нужное предыдущее предложение или выбери другой самостоятельный фрагмент, который отвечает на вопрос.')
    return ' '.join(fragments[i-1]['text'] for i in ids)


def evidence_id(card):
    """Bind selection to the exact supplied answer without asking an LLM to recopy it."""
    import hashlib
    return hashlib.sha256((str(card['id'])+'\n'+card['rendered_answer']).encode()).hexdigest()[:16]
