"""Airport names keyed by the exact IATA code supplied by the timetable."""

import re


# Names, not routes: never infer a particular airport from a city alone.
# Moscow: https://transport.mos.ru/common/upload/docs/1494424090_spravochnik-rus_view2.pdf
# Istanbul: https://www.turkishairlines.com/en-de/flights/flights-to-istanbul/
# Beijing: https://www.csair.com/sg/en/tourguide/Check-in_Procedures/online_checkin/
# Dubai: https://dubaiairports.ae/corporate/our-story/who-we-are
AIRPORT_LABELS = {
    'SVO': 'Шереметьево', 'DME': 'Домодедово', 'VKO': 'Внуково',
    'ZIA': 'Жуковский',
    'IST': 'Новый аэропорт Стамбула', 'SAW': 'Сабиха Гекчен',
    'PEK': 'Столичный', 'PKX': 'Дасин',
    'DXB': 'Международный аэропорт Дубая', 'DWC': 'Аль-Мактум',
}


def airport_code(city, code=''):
    code = code.strip().upper()
    if re.fullmatch(r'[A-Z]{3}', code):
        return code
    match = re.search(r'\(([A-Z]{3})\)', city, re.I)
    return match[1].upper() if match else ''


def airport_location(city, code=''):
    code = airport_code(city, code)
    if not code:
        return city
    base = re.sub(r'\s*\([A-Z]{3}\)', '', city, flags=re.I).strip()
    name = AIRPORT_LABELS.get(code)
    return f'{base} · {name} ({code})' if name else f'{base} ({code})'
