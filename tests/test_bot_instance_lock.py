"""Cross-process single-instance ownership without starting a bot or network client."""

import multiprocessing
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from vds_bot.instance_lock import AlreadyRunningError, ProcessInstanceLock


def _acquire_in_process(path, start, release, results, reads=None, first=None, slot=0):
    import vds_bot.bot as bot_mod

    real_path = Path(path)

    class CoordinatedPath:
        parent = real_path.parent

        def __fspath__(self):
            return str(real_path)

        def __str__(self):
            return str(real_path)

        def read_text(self, **kwargs):
            content = real_path.read_text(**kwargs)
            if reads is not None:
                reads.wait(timeout=10)
                if slot == 1:
                    assert first.wait(timeout=10)
            return content

        def unlink(self, **kwargs):
            return real_path.unlink(**kwargs)

    bot_mod.LOCK_PATH = CoordinatedPath()
    app = bot_mod.PcControlBotApp.create_for_tests()
    assert start.wait(timeout=10)
    try:
        app._acquire_lock()
    except SystemExit as error:
        results.put(("rejected", os.getpid(), error.code))
        return
    if first is not None and slot == 0:
        first.set()
    results.put(("acquired", os.getpid(), None))
    try:
        release.wait(timeout=15)
    finally:
        app._release_lock()


@pytest.mark.parametrize("contents", ["99999999", ""])
def test_stale_or_empty_lock_only_allows_one_process(tmp_path, contents):
    path = tmp_path / "bot.lock"
    path.write_text(contents, encoding="utf-8")
    ctx = multiprocessing.get_context("spawn")
    start, release, first = ctx.Event(), ctx.Event(), ctx.Event()
    results, reads = ctx.Queue(), ctx.Barrier(2)
    processes = [
        ctx.Process(target=_acquire_in_process, args=(str(path), start, release, results, reads, first, slot))
        for slot in range(2)
    ]
    try:
        for process in processes:
            process.start()
        start.set()
        outcomes = [results.get(timeout=12) for _ in processes]
        owners = [item for item in outcomes if item[0] == "acquired"]
        assert len(owners) == 1, outcomes
        assert path.read_text(encoding="utf-8").strip() == str(owners[0][1])
        assert sorted(item[0] for item in outcomes) == ["acquired", "rejected"]
    finally:
        release.set()
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        results.close()


def test_owner_crash_releases_lock_for_next_process(tmp_path):
    path = tmp_path / "bot.lock"
    ctx = multiprocessing.get_context("spawn")
    owner_start, owner_release, owner_results = ctx.Event(), ctx.Event(), ctx.Queue()
    succ_start, succ_release, succ_results = ctx.Event(), ctx.Event(), ctx.Queue()
    owner = ctx.Process(target=_acquire_in_process, args=(str(path), owner_start, owner_release, owner_results))
    successor = None
    try:
        owner.start()
        owner_start.set()
        assert owner_results.get(timeout=12)[0] == "acquired"
        owner.terminate()
        owner.join(timeout=5)
        successor = ctx.Process(target=_acquire_in_process, args=(str(path), succ_start, succ_release, succ_results))
        successor.start()
        succ_start.set()
        status, pid, _ = succ_results.get(timeout=12)
        assert status == "acquired"
        assert path.read_text(encoding="utf-8").strip() == str(pid)
    finally:
        succ_release.set()
        for process in (owner, successor):
            if process is not None:
                process.join(timeout=5)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
        owner_results.close()
        succ_results.close()


def test_process_instance_lock_direct_acquire_and_release(tmp_path):
    lock_file = tmp_path / "direct.lock"
    lock = ProcessInstanceLock(lock_file)
    lock.acquire()
    try:
        assert lock_file.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        lock.release()


def test_process_instance_lock_posix_flock_contention_raises_already_running(tmp_path, monkeypatch):
    lock_file = tmp_path / "posix.lock"
    lock_file.write_text("43210", encoding="ascii")

    flock_calls = []

    class FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        @staticmethod
        def flock(fd, op):
            flock_calls.append((fd, op))
            raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr("vds_bot.instance_lock.sys.platform", "linux")
    monkeypatch.setitem(sys.modules, "fcntl", FakeFcntl)

    lock = ProcessInstanceLock(lock_file)
    with pytest.raises(AlreadyRunningError) as exc_info:
        lock.acquire()

    assert exc_info.value.pid == 43210
    assert flock_calls and flock_calls[0][1] == (FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB)


def test_bot_state_and_pid_lock_resilience(tmp_path):
    import vds_bot.bot as bot_mod
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import ShutdownState

    lock_path = tmp_path / "bot.lock"
    state_path = tmp_path / "state.json"
    app = PcControlBotApp.create_for_tests(
        offset=0,
        last_alert_state="normal",
        chosen_vpn="happ",
        active_player_card=None,
        active_main_menu_message_id=None,
        shutdown=ShutdownState(awaiting_time_chat_id=None),
        last_stealth_prompt=None,
        antigravity_accounts_cache=None,
    )

    with patch.object(bot_mod, "LOCK_PATH", lock_path), patch.object(bot_mod, "STATE_PATH", state_path):
        # Stale/dead PID is replaced safely
        lock_path.write_text("99999999", encoding="utf-8")
        app._acquire_lock()
        assert lock_path.read_text(encoding="utf-8") == str(os.getpid())
        # Contending instance must exit cleanly while lock is held
        contender = PcControlBotApp.create_for_tests()
        with pytest.raises(SystemExit) as exc:
            contender._acquire_lock()
        assert exc.value.code == 0
        # After release, lock can be acquired again
        app._release_lock()
        app._acquire_lock()
        assert lock_path.read_text(encoding="utf-8") == str(os.getpid())
        app._release_lock()

        state_path.write_text(
            '{"offset": "bad-int", "chosen_vpn": "incy", "active_main_menu_message_id": 777}',
            encoding="utf-8",
        )
        app.load_state()
        assert app.chosen_vpn == "incy"
        assert app.active_main_menu_message_id == 777

def test_bot_lock_access_denied_and_poll_updates_429_409(tmp_path, monkeypatch):
    import vds_bot.bot as bot_mod
    from vds_bot.bot import PcControlBotApp

    lock_file = tmp_path / "bot.lock"
    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)

    holder = PcControlBotApp.create_for_tests()
    holder._acquire_lock()
    try:
        app = PcControlBotApp.create_for_tests()
        with pytest.raises(SystemExit):
            app._acquire_lock()
        assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    finally:
        holder._release_lock()

    app.offset = 0
    app.ui = MagicMock()
    app.ui.sanitize_error = str
    app.polling_session = MagicMock()

    resp_429 = MagicMock(status_code=429)
    resp_429.json.return_value = {"parameters": {"retry_after": 7}}
    app.polling_session.post.return_value = resp_429
    sleeps = []
    with patch("vds_bot.bot.time.sleep", side_effect=sleeps.append):
        app.poll_updates()
    assert sleeps == [7.0]

    resp_409 = MagicMock(status_code=409)
    app.polling_session.post.return_value = resp_409
    sleeps.clear()
    with patch("vds_bot.bot.time.sleep", side_effect=sleeps.append):
        app.poll_updates()
    assert sleeps == [5]

def test_acquire_lock_fails_fast_on_permission_error(tmp_path, monkeypatch):
    """Verify _acquire_lock exits with error code 1 instead of continuing on PermissionError."""
    import vds_bot.bot as bot_mod
    from vds_bot.bot import PcControlBotApp

    lock_file = tmp_path / "bot.lock"
    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)

    app = PcControlBotApp.create_for_tests()

    with patch("os.open", side_effect=PermissionError("Permission denied: bot.lock")), \
         pytest.raises(SystemExit) as exc_info:
        app._acquire_lock()

    assert exc_info.value.code == 1


def test_bot_app_init_acquires_lock_before_side_effects_and_passes_premium_cache_path(tmp_path, monkeypatch):
    import vds_bot.bot as bot_mod
    import vds_bot.power_flow as pf_mod

    lock_file = tmp_path / "bot.lock"
    state_file = tmp_path / "state.json"
    flow_file = tmp_path / "flow_state.json"
    flow_file.write_text('{"stage": "WORKSPACE_RUNNING", "expires_at": 9999999999}', encoding="utf-8")

    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)
    monkeypatch.setattr(bot_mod, "STATE_PATH", state_file)
    monkeypatch.setattr(bot_mod, "TELEGRAM_TOKEN", "test_tok")
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 123456)
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_file)

    holder = bot_mod.PcControlBotApp.create_for_tests()
    holder._acquire_lock()
    try:
        with patch.object(bot_mod, "PowerFlowManager") as pf_cls, \
             patch.object(bot_mod, "MonitoringManager") as mon_cls, \
             pytest.raises(SystemExit) as exc_info:
            bot_mod.PcControlBotApp()
        assert exc_info.value.code == 0
        pf_cls.assert_not_called()
        mon_cls.assert_not_called()
        assert flow_file.exists()
    finally:
        holder._release_lock()

    with patch.object(bot_mod, "TelegramBotApi"), \
         patch.object(bot_mod, "MqttGateway"), \
         patch("core.premium_checker.PremiumChecker") as prem_cls:
        app = bot_mod.PcControlBotApp()
        try:
            prem_cls.assert_called_once_with(cache_path=state_file.parent / "premium_cache.json")
        finally:
            app.stop()
