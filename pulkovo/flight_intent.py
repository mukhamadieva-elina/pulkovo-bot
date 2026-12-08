"""Keep exact flight inputs local; interpret free-form requests separately."""

import re
import time
from datetime import datetime

from .passenger_intents import disruption_advice
from .flight_cities import city_forms, city_key
from .flights import MOSCOW, NUMBER, OTHER_INTENT, normalize_number, parse_query, requested_date


def flight_input(text, previous=None, *, now=None):
    """Return (local query, needs semantic interpretation)."""
    text=text.casefold().replace('ё','е').strip()
    now=time.time() if now is None else now
    if OTHER_INTENT.search(text) or disruption_advice(text):
        return None, False
    day, rest, invalid=requested_date(text,datetime.fromtimestamp(now,MOSCOW).date())
    numbers=list(NUMBER.finditer(text))
    words=set(re.findall(r'\w+',NUMBER.sub(' ',rest)))
    # This is a grammar for exact commands, not a way to extract a city from
    # whatever words remain. Every free-form city request goes through the model.
    simple=bool(numbers and words <= {'рейс','рейса','на','а','пожалуйста','вылет','прилет'})
    simple=simple or bool(previous and (day or invalid) and words <= {'а','на'})
    simple=simple or bool(previous and text in ('вылет','прилет'))
    if simple:
        return parse_query(text,previous,now=now),False
    candidate=parse_query(text,previous,now=now)
    relevant=bool(previous or candidate is not None or numbers or
                  re.search(r'рейс|табло|вылет|прилет|улет|лететь|самолет|расписание|задерж|отмен',text))
    return None,relevant


def validate_flight_intent(value, text, previous=None, *, now=None):
    if not isinstance(value,dict) or value.get('intent') not in ('lookup','other'):
        raise ValueError('Некорректное намерение')
    if value['intent']=='other':
        return None
    query=value.get('query')
    if not isinstance(query,dict) or set(query)-{'number','city','mode','date','direction','nearest'}:
        raise ValueError('Некорректные поля поиска')
    query={k:v for k,v in query.items() if v is not None}
    previous=previous or {}
    if query.get('mode') not in (None,'city') or query.get('direction') not in (None,'arrival','departure'):
        raise ValueError('Некорректное направление')
    if 'nearest' in query and type(query['nearest']) is not bool:
        raise ValueError('Некорректный признак ближайшего рейса')
    explicit_numbers={normalize_number(m[0]) for m in NUMBER.finditer(text)}
    if query.get('city') and query.get('number'):
        # A newly named city replaces an inherited flight number. If the user
        # supplies a number explicitly, use that exact flight as the target.
        if explicit_numbers:
            query.pop('city',None)
            query.pop('mode',None)
        else:
            query.pop('number',None)
    if 'number' in query:
        if not isinstance(query['number'],str):
            raise ValueError('Некорректный номер')
        number=normalize_number(query['number'])
        available=set(explicit_numbers)
        if previous.get('number'):
            available.add(previous['number'])
        if not number or number not in available or query.get('city') or query.get('mode')=='city':
            raise ValueError('Номер отсутствует в сообщении или контексте')
        query['number']=number
    if 'city' in query:
        city=query['city']
        if not isinstance(city,str) or not re.fullmatch(r'[а-яА-ЯёЁa-zA-Z ()-]{2,80}',city):
            raise ValueError('Некорректный город')
        # Require a verbatim entity or the previous target, not a newly invented place.
        key=city_key(city)
        mentioned=any(f' {form} ' in f' {city_key(text)} ' for form in city_forms(city))
        if not key or (not mentioned and key not in city_forms(previous.get('city',''))):
            raise ValueError('Город отсутствует в сообщении или контексте')
        query['mode']='city'
    now=time.time() if now is None else now
    day,_,invalid=requested_date(text.casefold().replace('ё','е'),datetime.fromtimestamp(now,MOSCOW).date())
    if invalid:
        query.pop('date',None)
        query['error']='Укажите одну корректную дату: вчера, сегодня, завтра или послезавтра.'
    elif day:
        query['date']=day
    elif 'date' in query and query['date']!=previous.get('date'):
        raise ValueError('Дата отсутствует в сообщении или контексте')
    return query
