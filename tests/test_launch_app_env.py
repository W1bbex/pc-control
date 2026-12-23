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


def test_child_launchers_strip_tier1_secrets_including_telegram_user_id(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    from core.runtime_config import sanitized_child_env
    from desktop import codex_launch, sensors, vpn_manager

    secrets = {
        "MQTT_PASSWORD": "secret-mqtt-password",
        "TELEGRAM_BOT_TOKEN": "123:secret-token",
        "TELEGRAM_USER_ID": "999888777",
        "WINDOWS_PASSWORD": "secret-win-password",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)

    cleaned = sanitized_child_env()
    for k in secrets:
        assert k not in cleaned

    fake_exe = tmp_path / "dummy.exe"
    fake_exe.write_bytes(b"")

    def _assert_clean_popen(*_args, **kwargs):
        env = kwargs.get("env")
        assert isinstance(env, dict)
        for k in secrets:
            assert k not in env
        proc = MagicMock()
        proc.poll.return_value = 0
        proc.stdout = None
        proc.stderr = None
        return proc

    with (
        patch.object(codex_launch, "_codex_processes", return_value=[]),
        patch.object(codex_launch.subprocess, "Popen", side_effect=_assert_clean_popen) as mock_codex,
    ):
        codex_launch.diagnose_codex_launch("1", str(fake_exe), lambda _: None, timeout=0)
        assert mock_codex.call_count == 1

    with patch.object(vpn_manager.subprocess, "Popen", side_effect=_assert_clean_popen) as mock_vpn:
        ok, err = vpn_manager.VpnManagerMixin._launch_with_uac_fallback(str(fake_exe))
        assert ok is True and err is None
        assert mock_vpn.call_count == 1

    mixin = vpn_manager.VpnManagerMixin()
    mixin.config = {"apps": {"Antigravity": str(fake_exe)}}
    with (
        patch("core.antigravity.process.launch_ide", return_value=False),
        patch.object(vpn_manager.subprocess, "Popen", side_effect=_assert_clean_popen) as mock_ag,
    ):
        restarted, launch_err = mixin._relaunch_antigravity_after_heal()
        assert restarted is True and launch_err is None
        assert mock_ag.call_count == 1

    helper = sensors.SensorHelper(fake_exe)
    with patch.object(sensors.subprocess, "Popen", side_effect=_assert_clean_popen) as mock_sensor:
        helper.start()
        assert mock_sensor.call_count == 1
