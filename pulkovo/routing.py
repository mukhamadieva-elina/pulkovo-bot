"""Routing decisions shared by VK processing and the admin preview."""

import re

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
    parts=[card_reply(by_id[s['card_id']]['rendered_answer'],s.get('answer_scope','exact')) for s in selected]
    return '\n\n'.join(without_opening_greeting(p) if len(parts)>1 else p for p in parts)


def evidence_id(card):
    """Bind selection to the exact supplied answer without asking an LLM to recopy it."""
    import hashlib
    return hashlib.sha256((str(card['id'])+'\n'+card['rendered_answer']).encode()).hexdigest()[:16]
