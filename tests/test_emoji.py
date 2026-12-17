import unittest

from pulkovo.dialogue_rules import is_emoji_only
from test_feedback import FeedbackFixture


class EmojiDetectionTests(unittest.TestCase):
    def test_multiple_emoji_modifiers_sequences_and_punctuation(self):
        for text in ('👍🏼👍🏼👍🏼', '🙂', '🙂 🙃 ✈️', '👍🏿!', '👩🏽‍✈️', '👨‍👩‍👧‍👦',
                     '🇷🇺', '1️⃣', '❤️❤️', '🙏🏼🙏🏼', '👋👋', '✈️\n🙂'):
            with self.subTest(text=text):
                self.assertTrue(is_emoji_only(text))

    def test_questions_numbers_and_empty_input_are_not_reactions(self):
        for text in ('Где бизнес-зал? 👍🏼', 'SU123', '12.12', '123', '5', '???', '', '  ',
                     '\ufe0f', '\u200d', '🏼', '🙏 Спасибо', '👋 до свидания'):
            with self.subTest(text=text):
                self.assertFalse(is_emoji_only(text))


class EmojiProcessingTests(FeedbackFixture):
    def test_reaction_after_answer_does_not_repeat_card_or_call_ai(self):
        self.message('Где парковка?')
        self.ai.reset_mock()
        for text in ('👍🏼👍🏼👍🏼', '🙂🙃🙂', '👩🏽‍✈️', '👋👋'):
            self.now += 10
            row = self.message(text)
            self.assertEqual(row['outcome'], 'reaction')
            self.assertEqual(row['reply'], 'Чем могу Вам помочь?')
            self.assertIsNone(row['card_id'])
            self.assertEqual(row['prompt_tokens'] + row['completion_tokens'], 0)
        self.assertEqual(self.ai.mock_calls, [])
        self.assertEqual(self.db.all('SELECT * FROM tickets'), [])

    def test_question_with_emoji_still_uses_answer_selection(self):
        row = self.message('Где парковка? 👍🏼👍🏼👍🏼')
        self.assertEqual(row['outcome'], 'answer')
        self.ai.route.assert_called_once()

    def test_consent_and_staff_mode_still_take_priority(self):
        self.db.record_consent(11, 11, 'revoked', 'revoke')
        self.assertEqual(self.message('👍🏼👍🏼👍🏼')['outcome'], 'consent_required')
        self.message('/оператор')
        self.assertEqual(self.message('👍🏼👍🏼👍🏼')['outcome'], 'human_mode')
        self.assertEqual(self.ai.mock_calls, [])

    def test_existing_greeting_and_thanks_keep_their_replies(self):
        self.assertEqual(self.message('👋')['outcome'], 'greeting')
        self.assertEqual(self.message('🙏')['outcome'], 'thanks')
        self.assertEqual(self.ai.mock_calls, [])
