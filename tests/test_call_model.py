import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import call_model as model


class TransportTests(unittest.TestCase):
    def test_gpt_command_has_no_tools(self):
        command = model.model_command('gpt-6-luna')
        self.assertIn('--ignore-user-config', command)
        self.assertIn('features.multi_agent=false', command)
        self.assertIn('features.shell_tool=false', command)
        self.assertIn('features.apps=false', command)
        self.assertIn('model_reasoning_effort="low"', command)
        self.assertNotIn('claude', command)

    def test_claude_cannot_be_called(self):
        for name in ['claude-haiku-4-5', 'haiku', 'sonnet', 'opus']:
            with self.subTest(name=name), self.assertRaises(model.ModelError):
                model.model_command(name)

    @patch.object(model.subprocess, 'Popen')
    def test_final_message_file_ignores_stdout_noise(self, popen):
        proc = popen.return_value.__enter__.return_value
        proc.returncode = 0
        def communicate(prompt, timeout):
            command = popen.call_args.args[0]
            self.assertEqual(command[-1], '-')
            self.assertEqual(prompt, 'private data')
            Path(command[command.index('--output-last-message') + 1]).write_text('{"ok":true}')
            return 'startup noise', ''
        proc.communicate.side_effect = communicate
        self.assertEqual(model.request_json('private data', 'gpt-6-luna', lambda x: x), {'ok': True})

    @patch.object(model.time, 'sleep')
    @patch.object(model.subprocess, 'Popen')
    def test_invalid_json_is_not_saved(self, popen, sleep):
        proc = popen.return_value.__enter__.return_value
        proc.returncode = 0
        proc.communicate.return_value = ('not json', '')
        with self.assertRaises(model.ModelError):
            model.request_json('data', 'gpt-6-luna', lambda x: x)
        self.assertEqual(proc.communicate.call_count, 3)

    @patch.object(model.os, 'killpg')
    @patch.object(model.time, 'sleep')
    @patch.object(model.subprocess, 'Popen')
    def test_timeout_kills_process_group(self, popen, sleep, killpg):
        proc = popen.return_value.__enter__.return_value
        proc.communicate.side_effect = [subprocess.TimeoutExpired('codex', 120), ('', '')] * 3
        with self.assertRaisesRegex(model.ModelError, 'время'):
            model.request_json('data', 'gpt-6-luna', lambda x: x)
        self.assertEqual(killpg.call_count, 3)

    @patch.object(model.subprocess, 'Popen')
    def test_login_failure_does_not_retry_or_expose_output(self, popen):
        proc = popen.return_value.__enter__.return_value
        proc.returncode = 1
        proc.communicate.return_value = ('private data', '401 Unauthorized')
        with self.assertRaisesRegex(model.ModelError, 'требуется вход') as exc:
            model.request_json('private data', 'gpt-6-luna', lambda x: x)
        self.assertNotIn('private data', str(exc.exception))
        self.assertEqual(proc.communicate.call_count, 1)

    @patch.object(model, 'request_json')
    def test_text_summary_uses_validated_json(self, request):
        def run(prompt, selected, validate):
            self.assertIn('"text"', prompt)
            self.assertEqual(validate({'text': '  Сводка по данным  '}), 'Сводка по данным')
            for invalid in ({}, [], {'text': ''}, {'text': 12}):
                with self.assertRaises(ValueError):
                    validate(invalid)
            return 'Сводка по данным'
        request.side_effect = run
        self.assertEqual(model.request_text('данные'), 'Сводка по данным')

    def test_batch_is_atomic_on_invalid_item(self):
        with tempfile.TemporaryDirectory() as directory:
            tasks = [model.CallTask(Path(directory) / f'{i}.json', 'task', lambda x: x) for i in range(2)]
            with patch.object(model, 'request_json', side_effect=model.ModelError('invalid batch')):
                self.assertFalse(model.complete_calls(tasks, 'gpt-6-luna', 1, 0, 'test'))
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
