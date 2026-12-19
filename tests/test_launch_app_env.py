import pytest

import agent

pytestmark = pytest.mark.windows


def test_launch_app_expands_env_vars(tmp_path, monkeypatch):
    desktop_agent = agent.PCControlAgent.__new__(agent.PCControlAgent)
    desktop_agent.config = {}
    directory = str(tmp_path)
    monkeypatch.setenv("PC_CONTROL_TEST_DIR", directory)

    test_app_path = "%PC_CONTROL_TEST_DIR%\\test_app_dummy_12345.exe"
    desktop_agent.config["apps"] = {
        "test_app": {
            "steps": [
                {
                    "id": "test_step",
                    "label": "Test Step",
                    "command": [test_app_path],
                    "required": True,
                    "verification": {"type": "process_name", "targets": ["test_app_dummy_12345.exe"]},
                }
            ]
        }
    }

    with pytest.raises(FileNotFoundError) as exc_info:
        desktop_agent.launch_app("test_app")
    assert directory in str(exc_info.value)
    assert "%PC_CONTROL_TEST_DIR%" not in str(exc_info.value)
