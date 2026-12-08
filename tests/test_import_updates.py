from db_support import database_url
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from pulkovo.config import Config
from pulkovo.db import Database
from pulkovo.importer import import_workbook, preview_workbook, template_workbook
from web_client import authenticated_client


class ImportUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(database_url(self))
        self.cfg = Config(self.db.dsn,data_directory=Path(self.temp.name), admin_password='test-password', secret_key='test-secret')

    def card(self, **overrides):
        return self.db.save_card(dict(topic='Парковка', title='Как оплатить парковку?',
                                      answer='Оплатите парковку в терминале оплаты.',
                                      status='published', reviewed=1) | overrides)

    def excel(self, *rows):
        book = load_workbook(io.BytesIO(template_workbook()))
        for number, row in enumerate(rows, 2):
            for col, value in enumerate(row, 1):
                book.active.cell(number, col, value)
        output = io.BytesIO()
        book.save(output)
        book.close()
        return output.getvalue()

    def saved(self, card_id):
        return self.db.one('SELECT * FROM cards WHERE id=?', (card_id,))

    def test_topic_change_keeps_identity_publication_and_versions(self):
        ident = self.card(conditions='Только P1', action='handoff', source_key='old:row:4')
        before = self.saved(ident)
        raw = self.excel(['Транспорт', '  КАК   ОПЛАТИТЬ\nПАРКОВКУ? ', before['answer']])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(plan['rows'][0]['action'], 'topic')
        report = import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        after = self.saved(ident)
        self.assertEqual((report['added'], report['updated'], report['topics_updated']), (0, 1, 1))
        self.assertEqual(after['topic'], 'Транспорт')
        for key in ('id', 'title', 'answer', 'status', 'reviewed', 'source_key', 'action', 'conditions'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after['version'], 2)
        versions = self.db.all('SELECT * FROM card_versions WHERE card_id=? ORDER BY version', (ident,))
        self.assertEqual(json.loads(versions[0]['snapshot'])['topic'], 'Парковка')
        self.assertEqual(json.loads(versions[1]['snapshot'])['topic'], 'Транспорт')

    def test_answer_change_requires_review_and_keeps_old_text(self):
        ident = self.card(question_variants=['Где оплатить?'])
        old = self.saved(ident)
        raw = self.excel(['Транспорт', old['title'], 'Новая инструкция по оплате парковки.'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        candidate = plan['rows'][0]['candidates'][0]
        self.assertEqual(candidate['changes'], ['topic', 'answer'])
        self.assertEqual(candidate['answer'], old['answer'])
        report = import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        after = self.saved(ident)
        self.assertEqual((after['status'], after['reviewed']), ('draft', 0))
        self.assertEqual(after['answer'], 'Новая инструкция по оплате парковки.')
        self.assertEqual(after['question_variants'], old['question_variants'])
        self.assertEqual(report['answers_updated'], 1)
        snapshot = self.db.one('SELECT snapshot FROM card_versions WHERE card_id=? AND version=1', (ident,))
        self.assertEqual(json.loads(snapshot['snapshot'])['answer'], old['answer'])

    def test_dynamic_links_and_contacts_compare_as_displayed_text(self):
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('map','https://airport.example/map','public','Схема')")
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('phone','+7 800 123-45-67','public','Справочная')")
        ident = self.card(answer='Схема: {map}. Телефон: {phone}.')
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Схема: https://airport.example/map. Телефон: +7 800 123-45-67.'])
        plan = preview_workbook(self.db, raw, 'links.xlsx')
        self.assertEqual(plan['rows'][0]['action'], 'unchanged')
        report = import_workbook(self.db, raw, 'links.xlsx', plan=plan)
        self.assertEqual(report['skipped_existing'], 1)
        self.assertEqual(self.saved(ident)['answer'], 'Схема: {map}. Телефон: {phone}.')
        self.assertEqual(self.saved(ident)['version'], 1)

    def test_changed_text_keeps_existing_link_dynamic(self):
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('map','https://airport.example/map','public','Схема')")
        ident = self.card(answer='Схема: {map}.')
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Смотрите схему: https://airport.example/map.'])
        import_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(self.saved(ident)['answer'], 'Смотрите схему: {map}.')
        self.db.execute("UPDATE resources SET value='https://airport.example/new-map' WHERE key='map'")
        self.assertEqual(self.db.render_answer(self.saved(ident)), 'Смотрите схему: https://airport.example/new-map.')

    def test_ambiguous_match_requires_choice_before_any_writes(self):
        first = self.card()
        second = self.card(topic='Транспорт', answer='Другой способ оплаты парковки.')
        raw = self.excel(['Новое', 'Новый вопрос?', 'Новый ответ с https://airport.example/new'],
                         ['Парковка', 'Как оплатить парковку?', 'Исправленная инструкция по оплате.'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(plan['rows'][1]['action'], 'ambiguous')
        for choices in ({}, {'1': '999'}, {'1': 'new'}):
            with self.assertRaisesRegex(ValueError, 'выберите карточку'):
                import_workbook(self.db, raw, 'new.xlsx', plan=plan, choices=choices)
            self.assertEqual(len(self.db.cards()), 2)
            self.assertEqual(len(self.db.all('SELECT * FROM resources')), 0)
        report = import_workbook(self.db, raw, 'new.xlsx', plan=plan, choices={'1': str(second)})
        self.assertEqual((report['added'], report['updated']), (1, 1))
        self.assertEqual(self.saved(first)['version'], 1)
        self.assertEqual(self.saved(second)['version'], 2)

    def test_skipped_ambiguity_can_be_resolved_on_repeat_upload(self):
        first = self.card()
        self.card(topic='Транспорт')
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Исправленная инструкция по оплате.'])
        report = import_workbook(self.db, raw, 'new.xlsx', choices={'0': 'skip'})
        self.assertEqual((report['updated'], report['skipped_by_user']), (0, 1))
        report = import_workbook(self.db, raw, 'new.xlsx', choices={'0': str(first)})
        self.assertEqual(report['updated'], 1)

    def test_concurrent_card_edit_rejects_entire_import(self):
        ident = self.card()
        raw = self.excel(['Новое', 'Новый вопрос?', 'Ответ на новый вопрос.'],
                         ['Транспорт', 'Как оплатить парковку?', 'Новая инструкция по оплате парковки.'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.db.save_card(dict(self.saved(ident)) | {'answer': 'Правка сотрудника.'}, ident, 1)
        with self.assertRaisesRegex(ValueError, 'изменились после предпросмотра'):
            import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        self.assertEqual(len(self.db.cards()), 1)
        self.assertEqual(self.saved(ident)['answer'], 'Правка сотрудника.')
        self.assertEqual(self.db.all('SELECT * FROM import_batches'), [])

    def test_concurrent_new_match_or_resource_change_invalidates_preview(self):
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Схема: https://airport.example/map.'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.db.execute("INSERT INTO resources(key,value,visibility,label) VALUES ('map','https://airport.example/map','public','Схема')")
        self.card(answer='Схема: {map}.')
        with self.assertRaises(ValueError):
            import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.db.execute("UPDATE resources SET value='https://airport.example/changed' WHERE key='map'")
        with self.assertRaises(ValueError):
            import_workbook(self.db, raw, 'new.xlsx', plan=plan)

    def test_internal_records_are_not_promoted_by_public_import(self):
        ident = self.card(visibility='internal', status='draft', reviewed=0, answer='Внутренний контакт.')
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Публичный ответ по оплате парковки.'])
        report = import_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual((report['added'], report['updated']), (1, 0))
        self.assertEqual(self.saved(ident)['visibility'], 'internal')
        self.assertEqual(self.saved(ident)['version'], 1)

    def test_variants_change_becomes_draft_but_blank_preserves_variants(self):
        ident = self.card(question_variants=['Где оплатить?'])
        old = self.saved(ident)
        raw = self.excel([old['topic'], old['title'], old['answer'], 'Как заплатить?'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(plan['rows'][0]['action'], 'variants')
        import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        self.assertEqual(json.loads(self.saved(ident)['question_variants']), ['Как заплатить?'])
        self.assertEqual(self.saved(ident)['status'], 'draft')
        blank = self.excel([old['topic'], old['title'], old['answer'], ''])
        self.assertEqual(preview_workbook(self.db, blank, 'blank.xlsx')['rows'][0]['action'], 'unchanged')

    def test_same_file_rechecks_manual_edits_in_preview(self):
        raw = self.excel(['Парковка', 'Как оплатить парковку?', 'Инструкция по оплате из Excel.'])
        import_workbook(self.db, raw, 'new.xlsx')
        card = self.db.cards()[0]
        self.db.save_card(dict(card) | {'answer': 'Ответ изменен в админке.'}, card['id'], card['version'])
        plan = preview_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(plan['rows'][0]['action'], 'answer')
        report = import_workbook(self.db, raw, 'new.xlsx', plan=plan)
        self.assertEqual(report['updated'], 1)
        self.assertEqual(self.saved(card['id'])['answer'], 'Инструкция по оплате из Excel.')

    def test_duplicate_question_with_different_topic_in_file_is_rejected(self):
        raw = self.excel(['Парковка', 'Как оплатить?', 'Один ответ.'],
                         ['Транспорт', 'КАК   ОПЛАТИТЬ?', 'Другой ответ.'])
        with self.assertRaisesRegex(ValueError, 'повторяется вопрос'):
            import_workbook(self.db, raw, 'new.xlsx')
        self.assertEqual(self.db.cards(), [])

    def test_legacy_reordered_rows_match_question_not_source_position(self):
        def legacy(rows):
            book = Workbook()
            book.active.title = 'Обновл. таблица'
            book.active.append(['Тема', 'Вопрос', 'Ответ'])
            for row in rows:
                book.active.append(row)
            output = io.BytesIO()
            book.save(output)
            book.close()
            return output.getvalue()
        rows = [['Багаж', 'Первый вопрос?', 'Первый ответ достаточно подробный.'],
                ['Парковка', 'Второй вопрос?', 'Второй ответ достаточно подробный.']]
        import_workbook(self.db, legacy(rows), 'old.xlsx')
        raw = legacy([rows[1], ['Транспорт', rows[0][1], rows[0][2]]])
        report = import_workbook(self.db, raw, 'renamed.xlsx')
        self.assertEqual((report['added'], report['updated'], report['skipped_existing']), (0, 1, 1))
        self.assertEqual(len(self.db.cards()), 2)

    def upload(self, client, raw):
        response = client.post('/import', data={'csrf': 'test'}, files={'file': ('new.xlsx', raw)})
        self.assertEqual(response.status_code, 200)
        token = re.search(r'name="import_token" value="([^"]+)"', response.text)[1]
        return response, token

    def test_web_preview_shows_changes_and_commits_only_selected_candidate(self):
        first = self.card()
        second = self.card(topic='Транспорт', answer='Второй ответ про оплату.')
        raw = self.excel(['Новая тема', 'Как оплатить парковку?', 'Исправленная инструкция по оплате.'])
        client = authenticated_client(self.cfg, self.db)
        page, token = self.upload(client, raw)
        for text in ('Какую карточку обновить?', 'Второй ответ про оплату.', 'Исправленная инструкция по оплате.', 'Пропустить эту строку'):
            self.assertIn(text, page.text)
        response = client.post('/import/commit', data={'csrf': 'test', 'import_token': token})
        self.assertIn('выберите карточку или пропуск строки', response.text)
        self.assertEqual(self.saved(second)['version'], 1)
        response = client.post('/import/commit', data={'csrf': 'test', 'import_token': token, 'choice_0': str(second)}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.saved(first)['version'], 1)
        self.assertEqual(self.saved(second)['version'], 2)
        self.assertEqual(list((self.cfg.data_dir / 'imports').iterdir()), [])

    def test_web_stale_form_cannot_commit_other_tabs_file(self):
        client = authenticated_client(self.cfg, self.db)
        raw1 = self.excel(['Тема', 'Первый вопрос?', 'Первый ответ.'])
        raw2 = self.excel(['Тема', 'Второй вопрос?', 'Второй ответ.'])
        _, first = self.upload(client, raw1)
        _, second = self.upload(client, raw2)
        client.post('/import/commit', data={'csrf': 'test', 'import_token': first})
        self.assertEqual(self.db.cards(), [])
        client.post('/import/commit', data={'csrf': 'test', 'import_token': second})
        self.assertEqual(len(self.db.cards()), 1)
        self.assertEqual(self.db.cards()[0]['title'], 'Второй вопрос?')

    def test_web_concurrent_change_is_visible_and_does_not_overwrite(self):
        ident = self.card()
        client = authenticated_client(self.cfg, self.db)
        raw = self.excel(['Транспорт', 'Как оплатить парковку?', 'Инструкция по оплате парковки.'])
        _, token = self.upload(client, raw)
        self.db.save_card(dict(self.saved(ident)) | {'answer': 'Новая правка.'}, ident, 1)
        response = client.post('/import/commit', data={'csrf': 'test', 'import_token': token})
        self.assertEqual(response.status_code, 200)
        self.assertIn('изменились после предпросмотра', response.text)
        self.assertEqual(self.saved(ident)['answer'], 'Новая правка.')


if __name__ == '__main__':
    unittest.main()
