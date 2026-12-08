import hashlib
import io
import json
import re
import time
import unicodedata
import zipfile
import uuid

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from .resources import bind_answer, display_answer


SIMPLE_COLUMNS = ('Тема', 'Вопрос', 'Ответ', 'Другие формулировки')


def question_identity(card):
    return ' '.join(unicodedata.normalize('NFC', card['title']).casefold().split())


def template_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = 'База знаний'
    sheet.append(SIMPLE_COLUMNS)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='142437')
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    sheet.row_dimensions[1].height = 30
    for col, width in zip('ABCD', (27, 48, 85, 50)):
        sheet.column_dimensions[col].width = width
    for row in sheet.iter_rows(min_row=2,max_row=20,max_col=len(SIMPLE_COLUMNS)):
        for cell in row:
            cell.number_format = '@'
            cell.alignment = Alignment(wrap_text=True, vertical='top')
    sheet.freeze_panes = 'A2'
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def inspect_simple_sheet(sheet, filename):
    if sheet.max_row > 5000 or sheet.max_column > 30:
        raise ValueError('Превышен допустимый размер листа: 5000 строк, 30 столбцов.')
    if sheet.merged_cells.ranges:
        raise ValueError('На листе «База знаний» не должно быть объединённых ячеек: один вопрос — одна строка.')
    headers = [str(c.value or '').strip().casefold() for c in sheet[1]]
    if len([h for h in headers if h]) != len(set(h for h in headers if h)):
        raise ValueError('В заголовке повторяется название столбца.')
    if any(name.casefold() not in headers for name in SIMPLE_COLUMNS[:3]):
        raise ValueError('В первой строке нужны столбцы «Тема», «Вопрос», «Ответ». Скачайте шаблон.')
    if any(h and h not in {n.casefold() for n in SIMPLE_COLUMNS} for h in headers):
        raise ValueError('Есть неизвестные столбцы. Допустимы: ' + ', '.join(SIMPLE_COLUMNS) + '.')
    cards, seen = [], set()
    for number, cells in enumerate(sheet.iter_rows(min_row=2), 2):
        if any(c.data_type == 'f' for c in cells):
            raise ValueError(f'Строка {number}: вместо формул нужны текстовые значения.')
        values = [str(c.value).strip() if c.value is not None else '' for c in cells]
        if not any(values):
            continue
        if any(value and not headers[i] for i, value in enumerate(values)):
            raise ValueError(f'Строка {number}: есть данные в столбце без заголовка.')
        data = dict(zip(headers, values))
        topic, title, answer = (data.get(n.casefold(), '') for n in SIMPLE_COLUMNS[:3])
        if not topic or not title:
            raise ValueError(f'Строка {number}: заполните тему и вопрос.')
        key = 'simple:question:' + hashlib.sha256(question_identity({'topic':topic,'title':title}).encode()).hexdigest()
        if key in seen:
            raise ValueError(f'Строка {number}: повторяется вопрос. Оставьте для него одну строку с нужной темой и ответом.')
        seen.add(key)
        issues = []
        if not answer:
            issues.append('Не заполнен ответ.')
        elif len(answer) < 25:
            issues.append('Слишком краткий ответ: проверьте область применения.')
        if re.search(r'\[имя\]|\(ссылка\)|\b[ХхXx]{2}\b|https?:\s+//|замените этот', answer, re.I):
            issues.append('В ответе остались незаполненные подстановки.')
        cards.append(dict(topic=topic,title=title,answer=answer,question_variants=[v.strip() for v in data.get('другие формулировки','').splitlines() if v.strip()],conditions='',action='answer',visibility='public',status='draft',reviewed=0,issues=issues,source=f'{filename} · База знаний · строка {number}',source_key=key))
    if not cards:
        raise ValueError('В файле нет вопросов. Заполните строки под заголовком шаблона.')
    return cards


def inspect_workbook(raw, filename):
    if len(raw) > 10 * 1024 * 1024:
        raise ValueError("Excel должен быть меньше 10 МБ.")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if sum(f.file_size for f in archive.infolist()) > 50 * 1024 * 1024:
            raise ValueError("Слишком большой распакованный Excel.")
    book = load_workbook(io.BytesIO(raw), data_only=False)
    filename = unicodedata.normalize("NFC", filename)
    if 'База знаний' in book.sheetnames:
        try:
            return inspect_simple_sheet(book['База знаний'], filename)
        finally:
            book.close()
    if "Обновл. таблица" not in book.sheetnames:
        book.close()
        raise ValueError("Нужен лист «База знаний» из шаблона или «Обновл. таблица» из исходного файла заказчика.")
    cards = []
    filename = unicodedata.normalize("NFC", filename)
    for sheet in book:
        if sheet.max_row > 5000 or sheet.max_column > 30:
            raise ValueError("Превышен допустимый размер листа.")
        if sheet.title not in ("Обновл. таблица", "Полезные контакты"):
            continue
        parent = "Общее"
        sub = ""
        anchors = {}
        for merge in sheet.merged_cells.ranges:
            if merge.min_col == merge.max_col == 2:
                for row in range(merge.min_row + 1, merge.max_row + 1):
                    anchors[row] = merge.min_row
        by_row = {}
        for number, cells in enumerate(sheet.iter_rows(), 1):
            if any(cell.data_type == "f" for cell in cells):
                raise ValueError(f"Формула на листе {sheet.title}, строка {number}: нужны текстовые значения.")
            row = [str(c.value).strip() if c.value is not None else "" for c in cells]
            row += [""] * (3-len(row))
            a, b, c = row[:3]
            if sheet.title == "Обновл. таблица":
                if number == 1:
                    continue
                if a and not b and not c:
                    parent, sub = a, ""
                    continue
                if a:
                    sub = a
                if not b and c and number in anchors and anchors[number] in by_row:
                    previous = by_row[anchors[number]]
                    previous["answer"] += "\n\n[Вариант из строки " + str(number) + "]\n" + c
                    previous["issues"].append("Несколько вариантов ответа: нужно определить условия и убрать редакторские пометки.")
                    continue
                if not b:
                    continue
                title, answer, topic = b, c, parent + (" / " + sub if sub else "")
                action = "answer"
            else:
                if number == 1 or not a:
                    continue
                title, answer, topic, action = a, b, "Внутренние контакты", "handoff"
            issues = []
            if not answer:
                issues.append("Не заполнен ответ.")
            if len(answer) < 25:
                issues.append("Слишком краткий ответ: проверьте область применения.")
            if re.search(r"\[имя\]|\(ссылка\)|\b[ХхXx]{2}\b|https?:\s+//|\.\.\.", answer, re.I):
                issues.append("Незавершённый текст, подстановка или некорректная ссылка.")
            if re.search(r"\b20(?:0\d|1\d|2[0-4])\b", answer):
                issues.append("В ответе есть дата прошлых лет: проверить актуальность.")
            if "Потерялись вещи" in title and "правил вашей авиакомпании" in answer:
                issues.append("Возможное несоответствие ответа вопросу.")
            if sheet.title == "Полезные контакты":
                issues.append("Внутренний справочник. Публичность не согласована.")
            record = dict(topic=topic, title=title, answer=answer, question_variants=[], conditions="", action=action, visibility="internal" if sheet.title == "Полезные контакты" else "public", status="draft", reviewed=0, issues=issues, source=f"{filename} · {sheet.title} · строка {number}", source_key=f"{filename}:{sheet.title}:{number}")
            cards.append(record)
            by_row[number] = record
    book.close()
    return cards


def _build_plan(con, cards, digest):
    by_question = {}
    for row in con.execute("SELECT * FROM cards ORDER BY id"):
        card = dict(row)
        by_question.setdefault((card['visibility'], question_identity(card)), []).append(card)
    resources = {r['key']: r['value'] for r in con.execute("SELECT key,value FROM resources WHERE visibility='public'")}
    rows, seen = [], set()
    for card in cards:
        identity = (card['visibility'], question_identity(card))
        if identity in seen:
            raise ValueError(f"В файле повторяется вопрос «{card['title']}». Оставьте одну строку с нужной темой и ответом.")
        seen.add(identity)
        candidates = []
        for old in by_question.get(identity, []):
            answer = display_answer(old['answer'], resources) if old['visibility'] == 'public' else old['answer']
            incoming = display_answer(card['answer'], resources) if card['visibility'] == 'public' else card['answer']
            variants = json.loads(old['question_variants'])
            changes = []
            if old['topic'] != card['topic']:
                changes.append('topic')
            if answer.replace('\r\n', '\n').strip() != incoming.replace('\r\n', '\n').strip():
                changes.append('answer')
            # Empty optional cells do not erase formulations maintained in the admin panel.
            if card['question_variants'] and variants != card['question_variants']:
                changes.append('variants')
            action = ('answer' if 'answer' in changes else 'variants' if 'variants' in changes
                      else 'topic' if changes else 'unchanged')
            candidates.append(dict(id=old['id'], version=old['version'], topic=old['topic'],
                                   answer=answer, variants=variants, status=old['status'],
                                   action=action, changes=changes))
        rows.append(dict(card=card, candidates=candidates,
                         action='ambiguous' if len(candidates)>1 else candidates[0]['action'] if candidates else 'new'))
    return dict(digest=digest, rows=rows)


def preview_workbook(db, raw, filename):
    cards = inspect_workbook(raw, filename)
    with db.connect() as con:
        con.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        return _build_plan(con, cards, hashlib.sha256(raw).hexdigest())


def import_workbook(db, raw, filename, *, plan=None, choices=None):
    digest = hashlib.sha256(raw).hexdigest()
    cards = inspect_workbook(raw, filename)
    choices = choices or {}
    report = dict(added=0, updated=0, topics_updated=0, answers_updated=0,
                  variants_updated=0, skipped_existing=0, skipped_by_user=0,
                  needs_review=0, already_imported=False)
    with db.connect() as con:
        con.lock_writes()
        current_plan = _build_plan(con, cards, digest)
        if plan is not None and current_plan != plan:
            raise ValueError('База знаний или ссылки изменились после предпросмотра. Загрузите файл заново и проверьте изменения. Ничего не импортировано.')
        report['already_imported'] = bool(con.execute('SELECT 1 FROM import_batches WHERE digest=?', (digest,)).fetchone())
        selected = []
        for number, row in enumerate(current_plan['rows']):
            candidates = row['candidates']
            if len(candidates)>1:
                choice = choices.get(str(number), '')
                if choice == 'skip':
                    selected.append((row, None, True))
                    continue
                target = next((c for c in candidates if str(c['id']) == str(choice)), None)
                if target is None:
                    raise ValueError(f"Для вопроса «{row['card']['title']}» выберите карточку или пропуск строки.")
            else:
                target = candidates[0] if candidates else None
            selected.append((row, target, False))
        for row, target, skip in selected:
            if skip:
                report['skipped_by_user'] += 1
                continue
            if target and target['action'] == 'unchanged':
                report['skipped_existing'] += 1
                continue
            incoming = row['card']
            now = time.time()
            if target:
                card = dict(con.execute('SELECT * FROM cards WHERE id=?', (target['id'],)).fetchone())
                card['topic'] = incoming['topic']
                card['source'] = incoming['source']
                if 'variants' in target['changes']:
                    card['question_variants'] = json.dumps(incoming['question_variants'], ensure_ascii=False)
                    report['variants_updated'] += 1
                if 'answer' in target['changes']:
                    card['answer'] = (bind_answer(con, incoming['answer'], {})
                                      if card['visibility'] == 'public' else incoming['answer'])
                    card['issues'] = json.dumps(incoming['issues'], ensure_ascii=False)
                    report['answers_updated'] += 1
                if 'answer' in target['changes'] or 'variants' in target['changes']:
                    card.update(status='draft', reviewed=0)
                    report['needs_review'] += 1
                if 'topic' in target['changes']:
                    report['topics_updated'] += 1
                card['version'] += 1
                card['updated_at'] = now
                fields = ('topic','source','question_variants','answer','issues','status','reviewed','version','updated_at')
                con.execute('UPDATE cards SET '+','.join(f'{f}=?' for f in fields)+' WHERE id=?',
                            [card[f] for f in fields]+[card['id']])
                card_id = card['id']
                report['updated'] += 1
            else:
                card = dict(incoming)
                # File names, row positions and former questions are not stable identities.
                card['source_key'] = 'import:' + uuid.uuid4().hex
                if card['visibility'] == 'public':
                    card['answer'] = bind_answer(con, card['answer'], {})
                for field in ('question_variants', 'issues'):
                    card[field] = json.dumps(card[field], ensure_ascii=False)
                card['updated_at'] = now
                columns = list(card)
                cur = con.execute('INSERT INTO cards('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+')',
                                  [card[k] for k in columns])
                card_id = cur.lastrowid
                report['added'] += 1
                report['needs_review'] += 1
            snapshot = dict(con.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone())
            con.execute('INSERT INTO card_versions(card_id,version,snapshot,created_at) VALUES (?,?,?,?)',
                        (card_id, snapshot['version'], json.dumps(snapshot, ensure_ascii=False), now))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('import_card',?,?)", (str(card_id), now))
        con.execute('INSERT INTO import_batches(digest,filename,created_at,report) VALUES (?,?,?,?) '
                    'ON CONFLICT(digest) DO UPDATE SET filename=excluded.filename,created_at=excluded.created_at,report=excluded.report',
                    (digest, filename, time.time(), json.dumps(report)))
    return report
