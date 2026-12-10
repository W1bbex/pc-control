import tempfile
import unittest

import pytest

import agent


class TestLaunchAppEnvExpansion(unittest.TestCase):
    def setUp(self):
        self.agent = agent.PCControlAgent.__new__(agent.PCControlAgent)
        self.agent.config = {}

    def test_launch_app_expands_env_vars(self):
        with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("PC_CONTROL_TEST_DIR", directory)
            self._assert_expansion(directory)

    def _assert_expansion(self, directory):
        test_app_path = '%PC_CONTROL_TEST_DIR%\\test_app_dummy_12345.exe'

        self.agent.config['apps'] = {
            'test_app': {
                'steps': [
                    {
                        'id': 'test_step',
                        'label': 'Test Step',
                        'command': [test_app_path],
                        'required': True,
                        'verification': {'type': 'process_name', 'targets': ['test_app_dummy_12345.exe']}
                    }
                ]
            }
        }

        with self.assertRaises(FileNotFoundError) as ctx:
            self.agent.launch_app('test_app')
        self.assertIn(directory, str(ctx.exception))
        self.assertNotIn('%PC_CONTROL_TEST_DIR%', str(ctx.exception))

if __name__ == '__main__':
    unittest.main()
