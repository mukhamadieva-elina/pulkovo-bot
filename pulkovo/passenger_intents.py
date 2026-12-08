"""Small, conservative service intents that do not need an external model."""
import re
from .protection import normalized


def wants_staff(text):
    value=normalized(text).strip()
    if re.search(r'\b(?:не надо|не нужно|не хочу|не соединяйте|не переводите|без оператора)\b',value):
        return False
    return bool(re.fullmatch(
        r'(?:пожалуйста[, ]*)?(?:(?:хочу|можно|могу я)\s+(?:поговорить|связаться|пообщаться)\s+с\s+(?:живым\s+)?(?:человеком|сотрудником|оператором)|'
        r'(?:соедините|переведите|позовите|подключите)\s+(?:меня\s+)?(?:с\s+)?(?:живым\s+)?(?:человеком|сотрудником|оператором|оператора|сотрудника)|'
        r'(?:нужен|нужна)\s+(?:живой\s+)?(?:оператор|сотрудник|человек))'
        r'(?:[,!?. ]*(?:пожалуйста|соедините пожалуйста))?[,!?. ]*',value))


def emergency(text):
    value=normalized(text)
    if re.search(r'\b(?:не потерял|не пропал|не горит|нет пожара)\w*',value):
        return ''
    child=r'(?:ребен\w*|доч\w*|сын\w*|малыш\w*)'
    lost=r'(?:потерял\w*|пропал\w*|не могу найти)'
    if re.search(rf'\b{lost}.{{0,45}}\b{child}|\b{child}.{{0,45}}\b{lost}',value):
        return 'emergency_child'
    if re.search(r'\b(?:пожар|горит|задымление|угрожают|нападают|человек без сознания|не дышит)\b',value) and not re.search(r'\b(?:учения|если|что будет|пожарный)\b',value):
        return 'emergency_safety'
    return ''


def emergency_reply(reason):
    if reason=='emergency_child':
        return ('Сразу обратитесь к ближайшему сотруднику аэропорта или на стойку информации '
                'и сообщите, что потерялся ребенок. Не ждите ответа в чате.')
    lead='Сразу сообщите о происходящем ближайшему сотруднику аэропорта. Не ждите ответа в чате.'
    return lead+'\n\nОбращение отмечено как срочное и передано сотруднику поддержки.'


def disruption_advice(text):
    value=normalized(text)
    return bool(re.search(r'задерж\w*|отмен\w*',value)
                and re.search(r'что (?:мне |нам |теперь |дальше )*делать|как (?:мне |нам )?(?:поступить|действовать)|какие (?:мои |у меня )?права',value)
                and not re.search(r'когда|во сколько|на сколько|новое время|статус|какой выход',value))
