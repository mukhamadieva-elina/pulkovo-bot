"""Короткие реплики, для которых не нужен внешний ИИ."""

import re
import unicodedata


SESSION_INTRO = 'Здравствуйте! ✈️\nБот Пулково на связи, я постараюсь помочь с вашим вопросом!'
GREETING_PROMPT = 'Чем могу помочь?'
GREETING_TEXT = SESSION_INTRO
GREETING_IDLE_SECONDS = 24 * 60 * 60
THANKS_TEXT = 'Рад, что смог помочь! 🙂 Хорошего дня ✈️'
FAREWELL_TEXT = 'До свидания! 👋'
FEEDBACK_THANKS_TEXT = 'Спасибо за оценку!\n\nЕсли понадобится помощь, я на связи 🙂'


def is_emoji_only(text):
    """Recognize emoji reactions without swallowing words, flight numbers or dates."""
    value = re.sub(r'[0-9#*]\ufe0f?\u20e3', '🙂', text.strip())
    found = False
    for char in value:
        code = ord(char)
        if char.isspace() or char in '\ufe0e\ufe0f\u200d' or 0xE0020 <= code <= 0xE007F:
            continue
        if 0x1F3FB <= code <= 0x1F3FF:
            continue
        if (0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF
                or 0x2194 <= code <= 0x2199 or 0x23E9 <= code <= 0x23F3
                or 0x23F8 <= code <= 0x23FA or char in '©®‼⁉™ℹ↩↪⌚⌛⌨⏏Ⓜ▪▫▶◀◻◼◽◾⤴⤵⬅⬆⬇⬛⬜⭐⭕〰〽㊗㊙'):
            found = True
        elif unicodedata.category(char).startswith('P'):
            continue
        else:
            return False
    return found


def without_opening_greeting(text):
    """Remove only a standalone opening salutation; preserve the answer body."""
    result = re.sub(
        r'^\s*(?:здравствуй(?:те)?|привет|добрый\s+(?:день|вечер)|доброе\s+утро)'
        r'(?:[!.…]+\s*|\s*\n\s*)', '', text, count=1, flags=re.IGNORECASE)
    return result if result.strip() else text


def is_greeting(text):
    """Only a standalone greeting; never swallow a question after it."""
    if not text or len(text) > 160:
        return False
    value = unicodedata.normalize('NFKC', text).strip().casefold().replace('ё', 'е')
    if re.fullmatch(r'👋[\U0001f3fb-\U0001f3ff\ufe0f\s]*', value):
        return True
    value = re.sub(r'[.,!?…:;\-\s👋😊🙂☺\ufe0f\U0001f3fb-\U0001f3ff]+', ' ', value).strip()
    return bool(re.fullmatch(
        r'привет|приветик|приветствую(?: вас)?|здравствуй(?:те)?|здрасте|'
        r'доброе утро|добрый (?:день|вечер)|доброго (?:утра|дня|вечера|времени суток)|hello|hi', value))


def is_thanks(text):
    value=text.strip().casefold().replace('ё','е')
    if re.fullmatch(r'[🙏\ufe0f\s]+',value):
        return True
    value=re.sub(r'[.,!…:;\-\s🙏👍❤💙😊🙂☺\ufe0f🤝🙌👌🧡💚💛👏]+',' ',value).strip()
    if re.fullmatch(r'(?:теперь )?(?:все )?(?:понятно|ясно)|понял|поняла|вопросов больше нет|разобрался|разобралась',value):
        return True
    return bool(re.fullmatch(
        r'(?:(?:ок|окей|хорошо|понятно|ясно|понял|поняла) )?'
        r'(?:(?:(?:большое|огромное) )?спасибо(?: (?:большое|огромное|вам|тебе)){0,2}|благодарю(?: (?:вас|тебя))?|thanks|thank you)'
        r'(?: за (?:помощь|ответ|информацию|подсказку|разъяснение|пояснение))?'
        r'(?: (?:все понятно|теперь все понятно|все ясно|все получилось|разобрался|разобралась))?',value))


def is_farewell(text):
    """Match a complete farewell, not 'пока' inside an unfinished question."""
    if not text or len(text) > 160:
        return False
    value = unicodedata.normalize('NFKC', text).strip().casefold().replace('ё', 'е')
    value = re.sub(r'[.,!…:;\-\s👋🙏👍❤💙😊🙂☺\ufe0f🤝🙌👌🧡💚💛👏\U0001f3fb-\U0001f3ff]+', ' ', value).strip()
    farewell = r'(?:пока(?: пока)?|до свидания|до встречи|до скорого|всего (?:доброго|хорошего)|хорошего (?:дня|вечера)|доброй ночи|bye|goodbye|good bye)'
    thanks = r'(?:спасибо(?: (?:большое|вам)){0,2}|благодарю(?: вас)?)(?: за (?:помощь|ответ))?'
    return bool(re.fullmatch(rf'(?:(?:ну|все) )?(?:{thanks} )?{farewell}(?: (?:{farewell}|{thanks}))?', value))
