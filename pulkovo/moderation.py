"""Conservative local profanity detection; dissatisfaction is not abuse."""

import re
from dataclasses import dataclass

from detected_profanity import ProfanityDetector, normalize_text
from detected_profanity.lexicon import RU_FORMS, TRANSLIT_FORMS

from .protection import normalized
from .dialogue_rules import is_greeting, is_thanks, is_farewell


COURTESY_TEXT = 'Давайте чуть вежливее 🙂 Я здесь, чтобы помочь Вам.'

# The dependency owns the vocabulary; no offensive word list is stored here.
# Limit the detector to Russian/transliteration and require a complete normalized
# token match: the library's fuzzy substring matches can flag ordinary words.
DETECTOR = ProfanityDetector(languages=['ru', 'translit'])


def canonical_token(value):
    value = re.sub(r'[^\w]', '', normalize_text(value))
    return re.sub(r'(.)\1+', r'\1', value)


# Generated typo variants can themselves be ordinary words. Only vocabulary
# actually supplied by the dependency may confirm a complete token match.
LIBRARY_VOCABULARY = frozenset(canonical_token(word) for word in RU_FORMS + TRANSLIT_FORMS)


# Unknown words, numbers and attachments remain potentially useful content.
FILLER = {'ты', 'вы', 'бот', 'ну', 'же', 'да', 'это', 'просто', 'какой',
          'какая', 'какие', 'вот', 'блин', 'иди', 'идите', 'на', 'в',
          'пошел', 'пошёл', 'пошла', 'пошли', 'пошло', 'все', 'всё', 'этот'}

TOKENS = re.compile(r'[а-яёa-z0-9*@]+', re.IGNORECASE)
QUOTES = re.compile(r'«[^»]*»|"[^"\n]*"|“[^”]*”')
REPORTED = re.compile(
    r'\b(?:меня|мне|нас|нам|его|ее|её|ребенка|ребёнка|пассажира)\s+'
    r'(?:\w+\s+){0,3}(?:назва|обозва|обзыва|оскорб|руга|называ|написа|сказа)'
    r'|\b(?:сотрудник|водитель|охранник|пассажир|человек)\w*\s+'
    r'(?:\w+\s+){0,3}(?:сказа|написа|назва|обзыва|оскорб|руга)'
    r'|\b(?:цитат[аыу]|слово|означает|значит)\b')
# Keep safety-related wording intact for routing. Never reduce these messages
# to a courtesy response, even if they contain otherwise content-free insults.
SAFETY_CONTEXT = re.compile(r'\b(?:угрож|угроз|убью|убьет|убьёт|уби[тйв]|взорв|взрыв|бомб|пожар|горит|дым|изнасил|насили|удар|избил|избива|побил)[а-яё]*')


def offensive_spans(text):
    """Offsets refer to normalized text. Normalize only candidate words."""
    value = normalized(text)
    spans = []
    for token in TOKENS.finditer(value):
        candidate = canonical_token(token[0])
        if candidate in LIBRARY_VOCABULARY and any(canonical_token(match) == candidate for match in DETECTOR.detect(token[0])):
            spans.append(token.span())
    return value, spans


@dataclass(frozen=True)
class Moderation:
    detected: bool = False
    notify: bool = False
    local_intent: str = ''


def analyze(text):
    value, spans = offensive_spans(text)
    if not spans:
        return Moderation()
    quoted = [match.span() for match in QUOTES.finditer(value)]
    # A report or a quotation is not a reason to admonish the passenger.
    if REPORTED.search(value) or SAFETY_CONTEXT.search(value) or all(any(a <= start and end <= b for a,b in quoted) for start,end in spans):
        return Moderation(detected=True)
    remainder = value
    for start,end in reversed(spans):
        remainder = remainder[:start]+' '+remainder[end:]
    if is_greeting(remainder) or re.fullmatch(r'[\W_]*(?:здоров[ао]|дарова)[\W_]*', remainder):
        intent = 'greeting'
    elif is_thanks(remainder) or is_thanks(re.sub(r'^\s*ладно\b', '', remainder)):
        intent = 'thanks'
    elif is_farewell(remainder):
        intent = 'farewell'
    elif all(word in FILLER for word in re.findall(r'\w+', remainder)):
        intent = 'profanity'
    else:
        intent = ''
    return Moderation(detected=True, notify=True, local_intent=intent)


def profanity(text):
    """Return (detected, only_profanity), retaining any potential useful content."""
    result = analyze(text)
    return result.detected, result.local_intent == 'profanity'


def protect_decision(decision, text):
    """A courtesy decision must not conceal a safety report or a quotation."""
    if decision.get('action') != 'courtesy':
        return decision
    value = normalized(text)
    if SAFETY_CONTEXT.search(value):
        return dict(decision, action='handoff',kind='question',card_id=None,
                    handoff_reason='unsafe',reason='Сообщение об угрозе или опасности требует проверки сотрудником')
    result = analyze(text)
    if result.detected and not result.notify:
        raise ValueError('Это цитата или сообщение о чужом оскорблении. Не используй courtesy: обработай вопрос или жалобу по смыслу.')
    if not result.detected:
        return dict(decision,action='clarify',kind='other',card_id=None,answers=[],handoff_reason=None,
                    question='Какой вопрос об аэропорте Вас интересует?',reason='courtesy_not_supported')
    return decision
