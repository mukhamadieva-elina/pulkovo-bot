import unittest
from unittest.mock import patch

from pulkovo.moderation import analyze, offensive_spans
from moderation_support import synthetic_spans


class ModerationTests(unittest.TestCase):
    def test_installed_library_dictionary_is_used_without_copied_fixtures(self):
        from detected_profanity.lexicon import RU_FORMS
        for index, word in enumerate(RU_FORMS[:20]):
            # Failure output contains an index, not vocabulary from the dependency.
            with self.subTest(sample=index):
                self.assertTrue(analyze(word).detected)

    @patch('pulkovo.moderation.LIBRARY_VOCABULARY', frozenset({'ругательство'}))
    @patch('pulkovo.moderation.DETECTOR')
    def test_adapter_keeps_original_offsets_for_cyrillic_and_emoji(self, detector):
        detector.detect.side_effect = lambda word: ['ругательство'] if word == 'ругательство' else []
        value, spans = offensive_spans('✈️ Привет, ругательство!')
        self.assertEqual(len(spans), 1)
        start, end = spans[0]
        self.assertEqual(value[start:end], 'ругательство')

    @patch('pulkovo.moderation.LIBRARY_VOCABULARY', frozenset({'порт'}))
    @patch('pulkovo.moderation.DETECTOR')
    def test_library_substring_is_not_enough_to_admonish(self, detector):
        detector.detect.return_value = ['порт']
        self.assertFalse(analyze('аэропорт').detected)

    def test_neutral_airport_vocabulary_and_complaints_are_not_abuse(self):
        for text in ('Страхование багажа', 'Подстраховка в поездке', 'Аэропорт Херсон',
                     'Хулиганы в терминале', 'Налет на зубе', 'Ноябрьск', 'Елабуга',
                     'Ужасный сервис, где оставить жалобу?', 'Взять диалог себе',
                     'Мой ребенок потерялся', 'Где можно зарядить телефон?',
                     'Плохая уборка, мало свободных мест', 'Спасибо за помощь'):
            with self.subTest(text=text):
                result = analyze(text)
                self.assertFalse(result.detected)
                self.assertFalse(result.notify)

    def test_generated_typo_matches_cannot_flag_ordinary_words(self):
        for text in ('Расскажите про залы', 'Спасибо заранее', 'Она еще не прилетела',
                     'Ранее писала в чат', 'У них один рейс в день', 'bot', 'and', 'map'):
            with self.subTest(text=text):
                self.assertFalse(analyze(text).detected)

    @patch('pulkovo.moderation.offensive_spans', side_effect=synthetic_spans)
    def test_notification_preserves_useful_question(self, detector):
        result = analyze('Ругательство, где находится парковка?')
        self.assertTrue(result.detected)
        self.assertTrue(result.notify)
        self.assertEqual(result.local_intent, '')

    @patch('pulkovo.moderation.offensive_spans', side_effect=synthetic_spans)
    def test_short_social_messages_keep_their_intent(self, detector):
        cases = [('Ругательство', 'profanity'), ('Привет, ругательство', 'greeting'),
                 ('Спасибо, ругательство', 'thanks'), ('Пока, ругательство', 'farewell')]
        for text, intent in cases:
            with self.subTest(intent=intent):
                result = analyze(text)
                self.assertTrue(result.notify)
                self.assertEqual(result.local_intent, intent)

    @patch('pulkovo.moderation.offensive_spans', side_effect=synthetic_spans)
    def test_quotes_reports_and_danger_do_not_admonish_the_passenger(self, detector):
        for text in ('Меня назвали ругательство, куда пожаловаться?',
                     'Сотрудник сказал «ругательство»', '«Ругательство»',
                     'Ругательство, пожар!'):
            with self.subTest(text=text):
                result = analyze(text)
                self.assertTrue(result.detected)
                self.assertFalse(result.notify)
                self.assertEqual(result.local_intent, '')
