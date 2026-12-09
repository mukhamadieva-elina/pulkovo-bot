import io
import unittest
from unittest.mock import patch

from pulkovo.ai import AIError
from pulkovo.cli import main
from pulkovo.config import Config


class GigaChatCheckTests(unittest.TestCase):
    def run_check(self, result=None, error=None):
        output=io.StringIO()
        with patch('sys.argv',['cli','check-gigachat']), \
                patch('pulkovo.cli.Config.load',return_value=Config('postgresql://localhost/unused')), \
                patch('pulkovo.cli.Database') as database, \
                patch('pulkovo.ai.GigaChat') as ai, patch('sys.stdout',output):
            ai.return_value.call.return_value=result
            ai.return_value.call.side_effect=error
            try:
                main()
            finally:
                database.assert_not_called()
                ai.return_value.call.assert_called_once_with('GET','/models')
        return output.getvalue()

    def test_checks_models_without_database_or_chat_request(self):
        output=self.run_check({'data':[{'id':'GigaChat-2-Pro'},{'id':'untrusted\ntext'},None]})
        self.assertIn('GigaChat-2-Pro',output)
        self.assertNotIn('untrusted',output)
        self.assertIn('Тексты и изображения в модель не отправлялись',output)

    def test_failure_does_not_expose_raw_exception_or_secret(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_check(error=AIError('private token',http_status=401))
        self.assertIn('HTTP 401',str(caught.exception))
        self.assertNotIn('private token',str(caught.exception))

    def test_rejects_malformed_model_list(self):
        with self.assertRaisesRegex(SystemExit,'Неожиданный формат'):
            self.run_check({'data':'not a list'})
