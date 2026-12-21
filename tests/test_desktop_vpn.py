"""Domain tests for desktop VPN management (Incy/Happ URL scheme, rotation, and healing)."""

import json
import sqlite3
import threading
import time
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent import PCControlAgent
from desktop.launcher import LauncherMixin
from desktop.vpn_manager import VpnManagerMixin

pytestmark = pytest.mark.windows

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_incy_vpn_winerror_740_retries_with_runas_uac():
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"INCY": r"C:\Program Files\INCY\incy.exe"}}

    vpn = TestVpn()
    err_740 = OSError()
    err_740.winerror = 740

    with patch.object(vpn, "check_incy_vpn_active", side_effect=[False, True]), \
         patch.object(vpn, "probe_google_https", return_value=True), \
         patch("desktop.vpn_manager.psutil.process_iter", return_value=[]), \
         patch("desktop.vpn_manager.Path.exists", return_value=True), \
         patch("subprocess.Popen", side_effect=err_740), \
         patch("ctypes.windll.shell32.ShellExecuteW", return_value=42) as mock_shell:
        res = vpn.connect_incy_vpn(timeout=2)
        assert res.get("verified") is True
        mock_shell.assert_called_once()
        assert mock_shell.call_args[0][1] == "runas"


def test_connect_incy_vpn_returns_verified_false_when_google_probe_fails():
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {}

    vpn = TestVpn()
    with patch.object(vpn, "check_incy_vpn_active", return_value=True), \
         patch.object(vpn, "probe_google_https", return_value=False), \
         patch.object(vpn, "switch_next_incy_server", return_value={"success": False, "error": "blocked"}):
        res = vpn.connect_incy_vpn(verify_google=True)

    assert res["verified"] is False
    assert res["reason"] == "google_https_probe_failed"


def test_switch_next_incy_server_rejects_corrupt_prefs_and_stops_before_write(tmp_path):
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"INCY": str(tmp_path / "missing_incy.exe")}}

    vpn = TestVpn()
    pref_file = tmp_path / "incy" / "preferences.json"
    pref_file.parent.mkdir(parents=True)
    corrupt_raw = "{broken json"
    pref_file.write_text(corrupt_raw, encoding="utf-8")

    servers = [{"id": "srv-1", "name": "FI-1", "latency": 20}, {"id": "srv-2", "name": "DE-2", "latency": 35}]
    with patch.object(vpn, "get_incy_servers", return_value=servers), \
         patch.object(vpn, "_stop_incy_processes") as mock_stop, \
         patch("os.path.expandvars", side_effect=lambda s: str(pref_file) if "preferences.json" in s else s):
        res = vpn.switch_next_incy_server()

    assert res["success"] is False
    assert pref_file.read_text(encoding="utf-8") == corrupt_raw
    mock_stop.assert_called_once()

    pref_file.write_text(json.dumps({"selectedServerId": "srv-1", "customFlag": 42}), encoding="utf-8")
    call_order = []

    def _record_stop():
        call_order.append("stop")
        return True

    original_atomic = VpnManagerMixin._write_incy_preferences_atomic

    def _record_write(path_arg, prefs_arg):
        call_order.append("write")
        original_atomic(path_arg, prefs_arg)

    with patch.object(vpn, "get_incy_servers", return_value=servers), \
         patch.object(vpn, "_stop_incy_processes", side_effect=_record_stop), \
         patch.object(VpnManagerMixin, "_write_incy_preferences_atomic", side_effect=_record_write), \
         patch.object(vpn, "check_incy_vpn_active", return_value=True), \
         patch("os.path.expandvars", side_effect=lambda s: str(pref_file) if "preferences.json" in s else s):
        res_ok = vpn.switch_next_incy_server()

    assert res_ok["success"] is True
    assert call_order == ["stop", "write"]
    updated = json.loads(pref_file.read_text(encoding="utf-8"))
    assert updated["selectedServerId"] == "srv-2"
    assert updated["autoConnect"] is True
    assert updated["customFlag"] == 42


def test_heal_vpn_and_antigravity_returns_failed_when_relaunch_impossible(tmp_path):
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"Antigravity": str(tmp_path / "missing_ag.exe")}}

    vpn = TestVpn()
    with patch("core.antigravity.process.kill_ide"), \
         patch.object(vpn, "switch_next_incy_server", return_value={"success": True, "server": "DE-2", "latency": 30}), \
         patch.object(vpn, "probe_google_https", return_value=True), \
         patch("core.antigravity.process.launch_ide", side_effect=RuntimeError("no binary")), \
         patch("time.sleep"):
        res = vpn.heal_vpn_and_antigravity(attempts=1)

    assert res["success"] is False
    assert res["google_https_ok"] is True
    assert res["restarted_ide"] is False
    assert "no binary" in res["error"]


def test_connect_happ_vpn_invokes_url_scheme_and_verifies(tmp_path):
    exe = tmp_path / "Happ.exe"
    exe.write_bytes(b"")
    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {"apps": {"Happ": str(exe)}, "happ_ready_delay_seconds": 5}

    with patch.object(agent, "check_happ_vpn_active", side_effect=[False, False, True]), \
         patch("subprocess.Popen") as mock_popen, \
         patch("time.sleep"):
        res = agent.connect_happ_vpn(timeout=5.0)

    assert res == {"verified": True, "method": "url_scheme"}
    mock_popen.assert_called_once()
    args, kwargs = mock_popen.call_args
    assert args[0] == [str(exe), "happ://connect"]
    assert kwargs["cwd"] == str(tmp_path)


def test_connect_happ_vpn_returns_executable_not_found_without_polling(tmp_path):
    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {"apps": {"Happ": str(tmp_path / "missing_happ.exe")}}

    with patch.object(agent, "check_happ_vpn_active", return_value=False) as mock_check, \
         patch("subprocess.Popen") as mock_popen:
        res = agent.connect_happ_vpn(timeout=5.0)

    assert res == {"verified": False, "reason": "executable_not_found"}
    mock_check.assert_called_once()
    mock_popen.assert_not_called()


def test_connect_happ_vpn_winerror_740_retries_with_runas_and_handles_denial(tmp_path):
    exe = tmp_path / "Happ.exe"
    exe.write_bytes(b"")
    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {"apps": {"Happ": str(exe)}}
    err_740 = OSError()
    err_740.winerror = 740

    with patch.object(agent, "check_happ_vpn_active", side_effect=[False, True]), \
         patch("subprocess.Popen", side_effect=err_740), \
         patch("desktop.vpn_manager.shell_execute_runas", return_value=42) as mock_runas:
        res_ok = agent.connect_happ_vpn(timeout=5.0)

    assert res_ok == {"verified": True, "method": "url_scheme"}
    mock_runas.assert_called_once_with(str(exe), "happ://connect", str(tmp_path))

    with patch.object(agent, "check_happ_vpn_active", return_value=False), \
         patch("subprocess.Popen", side_effect=err_740), \
         patch("desktop.vpn_manager.shell_execute_runas", return_value=5):
        res_denied = agent.connect_happ_vpn(timeout=5.0)

    assert res_denied == {"verified": False, "reason": "uac_denied_or_failed", "code": 5}


def test_connect_happ_vpn_respects_cancel_event_and_timeout(tmp_path):
    exe = tmp_path / "Happ.exe"
    exe.write_bytes(b"")
    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {"apps": {"Happ": str(exe)}}

    cancel_event = threading.Event()
    cancel_event.set()
    with patch.object(agent, "check_happ_vpn_active", return_value=False), \
         patch("subprocess.Popen") as mock_popen:
        res_cancelled = agent.connect_happ_vpn(cancel_event=cancel_event, timeout=5.0)

    assert res_cancelled == {"cancelled": True}
    mock_popen.assert_not_called()

    with patch.object(agent, "check_happ_vpn_active", return_value=False), \
         patch("subprocess.Popen") as mock_popen:
        res_timeout = agent.connect_happ_vpn(timeout=0.0)

    assert res_timeout == {"verified": False, "reason": "vpn_verification_timeout"}
    mock_popen.assert_called_once()


def test_probe_google_https_accepts_204_and_404_rejects_url_error():
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 204
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp
        assert VpnManagerMixin.probe_google_https(timeout=1.0) is True

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://oauth2.googleapis.com",
            code=404,
            msg="Not Found",
            hdrs={},
            fp=None,
        )
        assert VpnManagerMixin.probe_google_https(timeout=1.0) is True

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.URLError(reason="Connection timed out")
        assert VpnManagerMixin.probe_google_https(timeout=1.0) is False


def test_get_incy_servers_filters_russia_and_sorts_by_latency(tmp_path):
    db_file = tmp_path / "incy.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute("CREATE TABLE servers (id TEXT, name TEXT, latency INTEGER, isActive INTEGER)")
    cur.executemany(
        "INSERT INTO servers VALUES (?, ?, ?, ?)",
        [
            ("s1", "🇩🇪 Германия", -1, 0),
            ("s2", "🇫🇮 Финляндия", 33, 0),
            ("s3", "🇷🇺 Россия", 20, 0),
            ("s4", "🇸🇪 Швеция", 80, 0),
            ("s5", "🇨🇭 Швейцария", 50, 0),
        ],
    )
    conn.commit()
    conn.close()

    with patch("os.path.expandvars", return_value=str(db_file)):
        servers = VpnManagerMixin.get_incy_servers()

    assert not any("россия" in s["name"].lower() for s in servers)
    de_srv = next(s for s in servers if "германия" in s["name"].lower())
    assert de_srv["latency"] == 9999
    assert [s["name"] for s in servers] == ["🇫🇮 Финляндия", "🇨🇭 Швейцария", "🇸🇪 Швеция", "🇩🇪 Германия"]


def test_vpn_probes_terminate_escalation_and_network_fallback(tmp_path, monkeypatch):
    from desktop import vpn_probes

    # stop_incy_processes: enumerate error -> False
    def _boom_iter(*_a, **_kw):
        raise RuntimeError("psutil fail")

    monkeypatch.setattr(vpn_probes.psutil, "process_iter", _boom_iter)
    assert vpn_probes.stop_incy_processes() is False

    # stop_incy_processes: terminate fails + kill escalates + still alive -> False
    stub = MagicMock()
    stub.info = {"name": "incy.exe", "pid": 42}
    stub.terminate.side_effect = RuntimeError("deny")
    stub.kill.side_effect = RuntimeError("deny kill")
    monkeypatch.setattr(vpn_probes.psutil, "process_iter", lambda *_a, **_kw: [stub])
    monkeypatch.setattr(vpn_probes.psutil, "wait_procs", lambda procs, timeout=0: ([], list(procs)))
    assert vpn_probes.stop_incy_processes() is False

    # load_incy_preferences: corrupt / non-dict raise ValueError
    corrupt = tmp_path / "prefs.json"
    corrupt.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupted"):
        vpn_probes.load_incy_preferences(corrupt)
    corrupt.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid"):
        vpn_probes.load_incy_preferences(corrupt)

    # run_network_probe: TCP fails, HTTP 204 succeeds; then both fail -> False
    class _FailSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settimeout(self, _t):
            pass

        def connect(self, _addr):
            raise OSError("refused")

    monkeypatch.setattr(vpn_probes.socket, "socket", lambda *_a, **_kw: _FailSock())
    mock_resp = MagicMock()
    mock_resp.getcode.return_value = 204
    mock_resp.__enter__.return_value = mock_resp
    with patch("desktop.vpn_probes.urllib.request.urlopen", return_value=mock_resp):
        assert vpn_probes.run_network_probe(timeout=0.5) is True
    with patch("desktop.vpn_probes.urllib.request.urlopen", side_effect=OSError("offline")):
        assert vpn_probes.run_network_probe(timeout=0.5) is False


def test_switch_next_incy_server_rotates_preferences_and_relaunches(tmp_path):
    pref_file = tmp_path / "preferences.json"
    pref_file.write_text(json.dumps({"selectedServerId": "s1", "autoConnect": False}), encoding="utf-8")

    class DummyAgent(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"INCY": "dummy_incy.exe"}}

        def check_incy_vpn_active(self):
            return True

    agent = DummyAgent()
    mock_servers = [
        {"id": "s1", "name": "Server 1", "latency": 30},
        {"id": "s2", "name": "Server 2", "latency": 45},
    ]

    with patch.object(VpnManagerMixin, "get_incy_servers", return_value=mock_servers), \
         patch("os.path.expandvars", return_value=str(pref_file)), \
         patch("psutil.process_iter", return_value=[]), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("subprocess.Popen") as mock_popen:
        res = agent.switch_next_incy_server()
        assert res["success"] is True
        assert res["server"] == "Server 2"
        assert res["server_id"] == "s2"

        saved_prefs = json.loads(pref_file.read_text(encoding="utf-8"))
        assert saved_prefs["selectedServerId"] == "s2"
        assert saved_prefs["autoConnect"] is True
        assert mock_popen.called


def test_heal_vpn_and_antigravity_orchestrates_switch_probe_and_restart():
    class DummyAgent(VpnManagerMixin):
        def __init__(self):
            self.config = {}

    agent = DummyAgent()
    with patch("core.antigravity.process.kill_ide") as mock_kill, \
         patch.object(agent, "switch_next_incy_server", return_value={"success": True, "server": "Sweden", "latency": 40}) as mock_switch, \
         patch.object(agent, "probe_google_https", return_value=True) as mock_probe, \
         patch("core.antigravity.process.launch_ide", return_value=True) as mock_launch:
        res = agent.heal_vpn_and_antigravity(attempts=2)

        assert res["success"] is True
        assert res["server"] == "Sweden"
        assert res["google_https_ok"] is True
        assert res["restarted_ide"] is True
        assert mock_kill.called
        assert mock_switch.called
        assert mock_probe.called
        assert mock_launch.called


def test_happ_vpn_active_checker_returns_bool():
    assert isinstance(PCControlAgent.check_happ_vpn_active(), bool)


def test_connect_happ_vpn_skips_uri_when_already_connected():
    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {"happ_ready_delay_seconds": 1}
    with patch.object(PCControlAgent, "check_happ_vpn_active", return_value=True), \
         patch("subprocess.Popen") as mock_popen:
        res = agent.connect_happ_vpn()
        assert res.get("verified") is True
        assert res.get("already_connected") is True
        mock_popen.assert_not_called()


def test_launcher_respects_connect_vpn_false_for_incy():
    """Verify launcher does not invoke INCY VPN when connect_vpn=False."""
    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {
                "apps": {"INCY": "C:\\Program Files\\INCY\\incy.exe"},
                "scenarios": {},
            }
            self.connect_incy_vpn = MagicMock()

    dl = DummyLauncher()
    with patch("shutil.which", return_value="C:\\Program Files\\INCY\\incy.exe"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("subprocess.Popen") as mock_popen, patch("psutil.process_iter", return_value=[]):
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        dl.launch_app("INCY", connect_vpn=False)
        dl.connect_incy_vpn.assert_not_called()


def test_vpn_manager_switch_server_returns_immediately_when_exe_missing():
    """Verify switch_next_incy_server returns error immediately without 25s polling when exe missing."""
    mgr = VpnManagerMixin()
    mgr._get_incy_lock = lambda: threading.Lock()
    mgr.get_incy_servers = MagicMock(return_value=[{"id": "101", "name": "NL-1", "latency": 50}])
    mgr._stop_incy_processes = MagicMock()
    mgr._load_incy_preferences = MagicMock(return_value={"selectedServerId": "101"})
    mgr._write_incy_preferences_atomic = MagicMock()
    mgr.check_incy_vpn_active = MagicMock(return_value=False)
    mgr.config = {"apps": {"INCY": "C:\\Missing\\incy.exe"}}

    start = time.monotonic()
    with patch("pathlib.Path.exists", return_value=False):
        res = mgr.switch_next_incy_server(target_server_id="101")
        elapsed = time.monotonic() - start
        assert elapsed < 2.0
        assert res["success"] is False
        assert "not found" in res["error"]


def test_vpn_and_hardware_locks_thread_safe_init():
    """Verify _get_incy_lock and _get_net_state_lock return valid locks under concurrent access."""
    from desktop.vpn_manager import VpnManagerMixin
    from system.hardware_monitor import HardwareMonitorMixin

    vpn_inst = VpnManagerMixin()
    hw_inst = HardwareMonitorMixin()

    incy_locks = []
    net_locks = []

    def _worker():
        incy_locks.append(vpn_inst._get_incy_lock())
        net_locks.append(hw_inst._get_net_state_lock())

    threads = [threading.Thread(target=_worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(lock is incy_locks[0] for lock in incy_locks)
    assert all(lock is net_locks[0] for lock in net_locks)


def test_vpn_manager_connect_incy_does_not_hold_lock_during_network_probe():
    """Verify connect_incy_vpn does not hold _get_incy_lock while performing network probe."""
    from desktop.vpn_manager import VpnManagerMixin

    vpn = VpnManagerMixin()
    vpn.config = {"vpn_ready_delay_seconds": 1}

    lock_held_during_probe = None

    def probe_wrapper(*args, **kwargs):
        nonlocal lock_held_during_probe
        lock = vpn._get_incy_lock()
        if hasattr(lock, "_is_owned"):
            lock_held_during_probe = lock._is_owned()
        else:
            acquired = lock.acquire(blocking=False)
            if acquired:
                lock.release()
                lock_held_during_probe = False
            else:
                lock_held_during_probe = True
        return True

    vpn.check_incy_vpn_active = probe_wrapper
    res = vpn.connect_incy_vpn(verify_google=False)
    assert res.get("verified") is True
    assert lock_held_during_probe is False


def test_vpn_manager_switch_next_server_superseded_by_newer_request():
    """Verify an active switch_next_incy_server wait loop aborts if superseded by a newer server switch."""
    from desktop.vpn_manager import VpnManagerMixin

    vpn = VpnManagerMixin()
    vpn.config = {}
    servers = [{"id": "s1", "name": "Server 1", "latency": 50}, {"id": "s2", "name": "Server 2", "latency": 60}]
    vpn.get_incy_servers = MagicMock(return_value=servers)
    vpn._stop_incy_processes = MagicMock()
    vpn._load_incy_preferences = MagicMock(return_value={"selectedServerId": "s1"})
    vpn._write_incy_preferences_atomic = MagicMock()
    vpn.check_incy_vpn_active = MagicMock(return_value=False)

    with patch("subprocess.Popen"), patch("pathlib.Path.exists", return_value=True):
        result_holder = []
        def _run_switch():
            res = vpn.switch_next_incy_server(target_server_id="s2")
            result_holder.append(res)

        t = threading.Thread(target=_run_switch)
        t.start()
        time.sleep(0.1)

        # Trigger switch 2 which increments _incy_generation
        vpn.switch_next_incy_server(target_server_id="s1")
        t.join(timeout=2.0)

        assert len(result_holder) == 1
        assert result_holder[0]["success"] is False
        assert "Superseded" in result_holder[0]["error"]


def test_vpn_manager_get_incy_servers_filters_dead_servers(tmp_path):
    """Verify get_incy_servers assigns fallback weight 9999 to dead servers with negative latency."""
    from desktop.vpn_manager import VpnManagerMixin

    db_path = tmp_path / "incy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE servers (id TEXT, name TEXT, latency INTEGER)")
    conn.execute("INSERT INTO servers VALUES ('s1', 'Germany', 45)")
    conn.execute("INSERT INTO servers VALUES ('s2', 'Россия Москва', 10)")
    conn.execute("INSERT INTO servers VALUES ('s3', 'Dead Server', -1)")
    conn.execute("INSERT INTO servers VALUES ('s4', 'Unchecked Server', NULL)")
    conn.commit()
    conn.close()

    with patch("pathlib.Path.exists", return_value=True), \
         patch("sqlite3.connect", return_value=sqlite3.connect(str(db_path))):
        servers = VpnManagerMixin.get_incy_servers()
        ids = [s["id"] for s in servers]
        assert "s1" in ids
        assert "s4" in ids
        assert "s3" in ids
        assert "s2" not in ids
        dead_srv = next(s for s in servers if s["id"] == "s3")
        assert dead_srv["latency"] == 9999
        # s1 (45ms) must come before s3 (9999ms)
        assert ids.index("s1") < ids.index("s3")


def test_stop_incy_processes_escalates_to_kill_and_aborts_switch_if_alive(tmp_path):
    proc = MagicMock(pid=4242)
    proc.info = {"name": "incy.exe", "pid": 4242}

    with patch("desktop.vpn_probes.psutil.process_iter", return_value=[proc]), \
         patch("desktop.vpn_probes.psutil.wait_procs", side_effect=[([], [proc]), ([proc], [])]):
        assert VpnManagerMixin._stop_incy_processes() is True
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()

    proc2 = MagicMock(pid=4343)
    proc2.info = {"name": "incy.exe", "pid": 4343}
    pref_file = tmp_path / "incy" / "preferences.json"
    pref_file.parent.mkdir(parents=True)
    orig_prefs = json.dumps({"selectedServerId": "srv-1"})
    pref_file.write_text(orig_prefs, encoding="utf-8")

    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {}

    vpn = TestVpn()
    servers = [{"id": "srv-1", "name": "FI-1", "latency": 10}, {"id": "srv-2", "name": "DE-2", "latency": 20}]
    with patch.object(vpn, "get_incy_servers", return_value=servers), \
         patch("desktop.vpn_probes.psutil.process_iter", return_value=[proc2]), \
         patch("desktop.vpn_probes.psutil.wait_procs", side_effect=[([], [proc2]), ([], [proc2])]), \
         patch("os.path.expandvars", side_effect=lambda s: str(pref_file) if "preferences.json" in s else s):
        res = vpn.switch_next_incy_server()

    assert res["success"] is False
    assert pref_file.read_text(encoding="utf-8") == orig_prefs


def test_incy_vpn_operations_do_not_hold_incy_lock_during_process_stop_or_launch(tmp_path):
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"INCY": str(tmp_path / "incy.exe")}, "vpn_ready_delay_seconds": 0}

    (tmp_path / "incy.exe").write_text("", encoding="utf-8")
    vpn = TestVpn()
    lock_held_events = []

    def record_lock(name):
        lock = vpn._get_incy_lock()
        lock_held_events.append((name, lock._is_owned()))

    def fake_stop():
        record_lock("stop")
        return True

    def fake_popen(*args, **kwargs):
        record_lock("popen")
        return MagicMock()

    vpn._stop_incy_processes = fake_stop
    vpn.get_incy_servers = MagicMock(return_value=[{"id": "1", "name": "NL", "latency": 10}])
    vpn._load_incy_preferences = MagicMock(return_value={})
    vpn._write_incy_preferences_atomic = MagicMock()
    vpn.check_incy_vpn_active = MagicMock(side_effect=[False, True, True, True])

    with patch("desktop.vpn_manager.psutil.process_iter", return_value=[MagicMock(info={"name": "incy.exe"})]), \
         patch("desktop.vpn_manager.subprocess.Popen", side_effect=fake_popen):
        res_conn = vpn.connect_incy_vpn(verify_google=False)
        res_sw = vpn.switch_next_incy_server(target_server_id="1")

    assert res_conn.get("verified") is True
    assert res_sw.get("success") is True
    assert lock_held_events == [("stop", False), ("popen", False), ("stop", False), ("popen", False)]


def test_launcher_skips_incy_heal_for_happ_and_aborts_required_antigravity_on_heal_failure(tmp_path):
    from desktop.launcher import LauncherMixin

    ag_exe = tmp_path / "Antigravity.exe"
    ag_exe.write_text("", encoding="utf-8")

    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {"apps": {"Antigravity": str(ag_exe)}}
            self.workspace_cancellations = {}
            self.workspace_lock = threading.Lock()
            self.probe_google_https = MagicMock(return_value=False)
            self.heal_vpn_and_antigravity = MagicMock(return_value={"success": False, "error": "no working server"})

    launcher = DummyLauncher()
    with patch("desktop.launcher.subprocess.Popen") as mock_popen, \
         patch("desktop.launcher.psutil.process_iter", return_value=[]):
        # 1) selected_vpn="happ" must NOT invoke INCY heal_vpn_and_antigravity
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        with patch.object(launcher, "_verify_process_step", return_value=None):
            res_happ = launcher.launch_app("Antigravity", vpn="happ", connect_vpn=False)
        assert res_happ["success"] is True
        launcher.heal_vpn_and_antigravity.assert_not_called()
        mock_popen.assert_called_once()

        # 2) selected_vpn="incy" with heal failure must abort required Antigravity launch instead of spawning IDE
        mock_popen.reset_mock()
        res_incy = launcher.launch_app("Antigravity", vpn="incy", connect_vpn=False)
        assert res_incy["success"] is False
        assert res_incy["reason"] == "no working server"
        launcher.heal_vpn_and_antigravity.assert_called_once()
        mock_popen.assert_not_called()


def test_connect_incy_vpn_and_switch_server_share_generation_token(tmp_path):
    from desktop.vpn_manager import VpnManagerMixin

    incy_exe = tmp_path / "incy.exe"
    incy_exe.write_text("", encoding="utf-8")
    pref_path = tmp_path / "preferences.json"
    pref_path.write_text('{"selectedServerId": "s1"}', encoding="utf-8")

    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {"apps": {"INCY": str(incy_exe)}, "vpn_ready_delay_seconds": 0}

    vpn = TestVpn()
    stop_entered = threading.Event()
    allow_stop_finish = threading.Event()

    def slow_stop():
        stop_entered.set()
        assert allow_stop_finish.wait(timeout=3.0)
        return True

    vpn._stop_incy_processes = slow_stop
    vpn.get_incy_servers = MagicMock(return_value=[{"id": "s2", "name": "S2", "latency": 10}])
    vpn.check_incy_vpn_active = MagicMock(side_effect=[False, True])

    sw_results = []
    with patch("desktop.vpn_manager.psutil.process_iter", return_value=[MagicMock(info={"name": "incy.exe"})]), \
         patch("desktop.vpn_manager.subprocess.Popen") as mock_popen, \
         patch("os.path.expandvars", side_effect=lambda s: str(pref_path) if "preferences.json" in s else s):
        t_sw = threading.Thread(target=lambda: sw_results.append(vpn.switch_next_incy_server(target_server_id="s2")))
        t_sw.start()
        assert stop_entered.wait(timeout=2.0)

        vpn._stop_incy_processes = MagicMock(return_value=True)
        res_conn = vpn.connect_incy_vpn(verify_google=False)
        allow_stop_finish.set()
        t_sw.join(timeout=3.0)

    assert res_conn["verified"] is True
    assert len(sw_results) == 1
    assert sw_results[0]["success"] is False
    assert "Superseded" in sw_results[0]["error"]
    mock_popen.assert_called_once()


def test_heal_vpn_and_antigravity_requires_active_incy_tunnel_for_fallback():
    class TestVpn(VpnManagerMixin):
        def __init__(self):
            self.config = {}

    vpn = TestVpn()
    with patch("core.antigravity.process.kill_ide"), \
         patch.object(vpn, "switch_next_incy_server", return_value={"success": False, "error": "no servers"}), \
         patch.object(vpn, "check_incy_vpn_active", return_value=False), \
         patch.object(vpn, "probe_google_https", return_value=True), \
         patch("core.antigravity.process.launch_ide") as mock_launch, \
         patch("time.sleep"):
        res_fail = vpn.heal_vpn_and_antigravity(attempts=1)

    assert res_fail["success"] is False
    mock_launch.assert_not_called()

    with patch("core.antigravity.process.kill_ide"), \
         patch.object(vpn, "switch_next_incy_server", return_value={"success": False, "error": "switch failed"}), \
         patch.object(vpn, "check_incy_vpn_active", return_value=True), \
         patch.object(vpn, "probe_google_https", return_value=True), \
         patch("core.antigravity.process.launch_ide", return_value=True) as mock_launch_ok, \
         patch("time.sleep"):
        res_ok = vpn.heal_vpn_and_antigravity(attempts=1)

    assert res_ok["success"] is True
    assert res_ok["server"] == "Текущий сервер INCY"
    mock_launch_ok.assert_called_once()


def test_connect_incy_vpn_aborts_when_existing_process_fails_to_stop(tmp_path):
    incy_exe = tmp_path / "incy.exe"
    incy_exe.write_bytes(b"")
    pref_file = tmp_path / "preferences.json"
    pref_file.write_text('{"autoConnect": false}', encoding="utf-8")

    vpn = VpnManagerMixin()
    vpn.config = {"apps": {"INCY": str(incy_exe)}}

    with patch.object(vpn, "check_incy_vpn_active", return_value=False), \
         patch("desktop.vpn_manager.psutil.process_iter", return_value=[MagicMock(info={"name": "incy.exe"})]), \
         patch.object(vpn, "_stop_incy_processes", return_value=False), \
         patch("desktop.vpn_manager.subprocess.Popen") as mock_popen, \
         patch("os.path.expandvars", side_effect=lambda s: str(pref_file) if "preferences.json" in s else s):
        res = vpn.connect_incy_vpn()

    assert res == {"verified": False, "reason": "failed_to_stop_existing_incy"}
    assert json.loads(pref_file.read_text(encoding="utf-8"))["autoConnect"] is False
    mock_popen.assert_not_called()


def test_vpn_probes_stop_incy_escalation_and_prefs_validation(tmp_path):
    from desktop import vpn_probes

    assert vpn_probes.load_incy_preferences(tmp_path / "missing.json") == {}
    bad_type = tmp_path / "list.json"
    bad_type.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid INCY preferences"):
        vpn_probes.load_incy_preferences(bad_type)

    with patch("desktop.vpn_probes.psutil.process_iter", side_effect=OSError("no access")):
        assert vpn_probes.stop_incy_processes() is False

    stubborn = MagicMock(info={"name": "incy.exe", "pid": 555})
    stubborn.pid = 555
    with (
        patch("desktop.vpn_probes.psutil.process_iter", return_value=[stubborn]),
        patch("desktop.vpn_probes.psutil.wait_procs", side_effect=[([], [stubborn]), ([], [stubborn])]),
    ):
        assert vpn_probes.stop_incy_processes() is False
    stubborn.terminate.assert_called_once()
    stubborn.kill.assert_called_once()

    with (
        patch("desktop.vpn_probes.psutil.process_iter", return_value=[stubborn]),
        patch("desktop.vpn_probes.psutil.wait_procs", side_effect=RuntimeError("wait failed")),
    ):
        assert vpn_probes.stop_incy_processes() is False
