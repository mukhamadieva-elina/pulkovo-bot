"""Contextual actions below replies. Links come from approved answer text."""

import json
import re
from urllib.parse import urlsplit

from .resources import default_resource_label


URL = re.compile(r'https?://[^\s<>"\[\]«»]+')
BOARD_LABELS = {
    ('pulkovoairport.ru', '/passengers/departure'): 'Табло вылетов',
    ('pulkovoairport.ru', '/passengers/arrival'): 'Табло прилетов',
}


def valid_link_url(value):
    if len(value)>2048 or any(ord(char)<33 for char in value):
        return False
    try:
        parts=urlsplit(value)
        parts.port  # Reject malformed ports before passing a keyboard to VK.
        return parts.scheme in ('http','https') and bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


def button_label(url, labels):
    parts=urlsplit(url)
    fallback=BOARD_LABELS.get((parts.hostname,parts.path.rstrip('/')),default_resource_label(url))
    label=' '.join((labels.get(url) or '').split()) or fallback
    if label.startswith(('http://','https://')):
        label='Сайт: '+parts.hostname.removeprefix('www.')
    return label if len(label)<=40 else label[:39].rstrip()+'…'


def link_buttons(text, resources=()):
    labels={row['value']:row.get('label','') for row in resources if row.get('visibility')=='public'}
    seen=set()
    buttons=[]
    for match in URL.finditer(text):
        url=match[0].rstrip('.,;!')
        while url.endswith(')') and url.count(')')>url.count('('):
            url=url[:-1]
        if url in seen or not valid_link_url(url):
            continue
        seen.add(url)
        buttons.append([{'action':{'type':'open_link','label':button_label(url,labels),'link':url}}])
        if len(buttons)==3:
            break
    return buttons


def reply_keyboard(text, resources=()):
    buttons=link_buttons(text,resources)
    return json.dumps({'inline':True,'one_time':False,'buttons':buttons},ensure_ascii=False) if buttons else None
