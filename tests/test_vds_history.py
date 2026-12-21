"""Tests for VDS telemetry history persistence, chart rendering, and numeric/alert guards."""

import contextlib
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from vds_bot.history import TelemetryHistory
from vds_bot.monitoring import MonitoringManager
from vds_bot.monitoring_format import (
    format_duration,
    format_number,
)
from vds_bot.monitoring_format import format_memory_gib as _format_memory_gib


def test_history_insert_sanitizes_non_finite_metrics_and_invalid_idle_seconds(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.db")
    now_ts = int(time.time())

    history.insert(
        {
            "ts": now_ts,
            "host": "workstation",
            "cpu": {"load_percent": float("inf"), "temp_c": float("nan")},
            "gpu": {"load_percent": float("-inf"), "temp_c": True, "power_w": 55.5},
            "memory": {"used_percent": float("nan")},
            "disks": [{"drive": "C:", "used_percent": float("inf")}],
            "network": {"download_mbps": float("nan"), "upload_mbps": 12.25},
            "idle_seconds": "bad",
            "user_active": True,
        }
    )
    history.insert({"ts": now_ts + 1, "idle_seconds": True})
    history.insert({"ts": now_ts + 2, "idle_seconds": float("inf")})
    history.insert({"ts": now_ts + 3, "idle_seconds": 42.9})

    with contextlib.closing(sqlite3.connect(history.path)) as conn:
        rows = conn.execute(
            "SELECT ts, cpu_load, cpu_temp, gpu_load, gpu_temp, gpu_power, ram_percent, "
            "disk_c_percent, download_mbps, upload_mbps, idle_seconds "
            "FROM telemetry ORDER BY ts"
        ).fetchall()

    assert len(rows) == 4
    first = rows[0]
    assert first[0] == now_ts
    assert first[1] is None
    assert first[2] is None
    assert first[3] is None
    assert first[4] is None
    assert first[5] == 55.5
    assert first[6] is None
    assert first[7] is None
    assert first[8] is None
    assert first[9] == 12.25
    assert first[10] is None

    assert rows[1][10] is None
    assert rows[2][10] is None
    assert rows[3][10] == 42


@pytest.mark.parametrize(
    "bad_ts",
    [float("inf"), float("-inf"), float("nan"), 1e15, -500, True, "not-a-ts"],
)
def test_history_insert_replaces_out_of_range_or_non_finite_timestamps(tmp_path, bad_ts):
    history = TelemetryHistory(tmp_path / "telemetry.db")
    before = int(time.time()) - 5
    history.insert({"ts": bad_ts, "cpu": {"load_percent": 33.0}})
    after = int(time.time()) + 5

    with contextlib.closing(sqlite3.connect(history.path)) as conn:
        ts_values = [row[0] for row in conn.execute("SELECT ts FROM telemetry").fetchall()]

    assert len(ts_values) == 1
    assert before <= ts_values[0] <= after


def test_history_render_chart_ignores_corrupt_db_timestamps_and_uses_accurate_legend(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.db")
    now = int(time.time())
    history.insert({"ts": now - 180, "cpu": {"load_percent": 20.0}, "user_active": True})
    history.insert({"ts": now - 60, "cpu": None, "gpu": {"load_percent": 35.0}, "user_active": False})

    with contextlib.closing(sqlite3.connect(history.path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO telemetry (ts, host, cpu_load) VALUES (?, ?, ?)",
            (10**14, "corrupt", 99.0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO telemetry (ts, host, cpu_load) VALUES (?, ?, ?)",
            (-999999, "corrupt", 10.0),
        )
        conn.commit()

    mock_fig = MagicMock()
    mock_axes = [MagicMock() for _ in range(4)]
    mock_plt = MagicMock()
    mock_plt.subplots.return_value = (mock_fig, mock_axes)
    mock_fig.savefig.side_effect = lambda buf, *args, **kwargs: buf.write(b"PNG")

    with patch("vds_bot.history.HAS_MATPLOTLIB", True), \
         patch("vds_bot.history.plt", mock_plt, create=True), \
         patch("vds_bot.history.mdates", MagicMock(), create=True):
        chart_bytes, point_count = history.render_chart(3600, "1 час")

    assert chart_bytes == b"PNG"
    assert point_count >= 2
    fill_labels = [call.kwargs.get("label") for call in mock_axes[0].fill_between.call_args_list]
    assert "ПК включён" not in fill_labels
    assert "Есть телеметрия" in fill_labels
    telemetry_fill_call = next(
        call for call in mock_axes[0].fill_between.call_args_list
        if call.kwargs.get("label") == "Есть телеметрия"
    )
    telemetry_series = telemetry_fill_call.args[2]
    assert telemetry_series.count(100) >= 2


def test_history_render_chart_returns_valid_png_bytes(tmp_path):
    pytest.importorskip("matplotlib")
    history = TelemetryHistory(tmp_path / "telemetry.db")
    now = int(time.time())
    history.insert(
        {
            "ts": now - 240,
            "host": "workstation",
            "cpu": {"load_percent": 22.5, "temp_c": 48.0},
            "gpu": {"load_percent": 15.0, "temp_c": 44.0, "power_w": 35.0},
            "memory": {"used_percent": 41.2},
            "disks": [{"drive": "C:", "used_percent": 55.0}],
            "network": {"download_mbps": 12.4, "upload_mbps": 3.1},
            "user_active": True,
        }
    )
    history.insert(
        {
            "ts": now - 120,
            "host": "workstation",
            "cpu": {"load_percent": 37.0, "temp_c": 54.0},
            "gpu": {"load_percent": 42.0, "temp_c": 52.0, "power_w": 85.0},
            "memory": {"used_percent": 44.8},
            "disks": [{"drive": "C:", "used_percent": 55.1}],
            "network": {"download_mbps": 28.0, "upload_mbps": 6.2},
            "user_active": True,
        }
    )
    history.insert(
        {
            "ts": now - 60,
            "host": "workstation",
            "cpu": {"load_percent": 18.0, "temp_c": 45.0},
            "gpu": {"load_percent": 10.0, "temp_c": 41.0, "power_w": 25.0},
            "memory": {"used_percent": 40.0},
            "disks": [{"drive": "C:", "used_percent": 55.1}],
            "network": {"download_mbps": 5.5, "upload_mbps": 1.2},
            "user_active": False,
        }
    )

    chart_bytes, point_count = history.render_chart(3600, "1 час")

    assert isinstance(chart_bytes, bytes)
    assert len(chart_bytes) > 8
    assert chart_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert point_count >= 3


def test_formatters_and_alerts_guard_against_non_finite_booleans_and_bad_timestamps():
    assert format_number(float("inf")) == "н/д"
    assert format_number(float("-inf"), "%", 1) == "н/д"
    assert format_number(float("nan"), "°C") == "н/д"
    assert format_number(True, "%") == "н/д"
    assert format_number(42.6, "%") == "43%"
    assert format_duration(float("inf")) == "н/д"
    assert format_duration(float("nan")) == "н/д"
    assert format_duration(True) == "н/д"
    assert _format_memory_gib({"used_bytes": float("inf")}, "used") == "н/д"
    assert _format_memory_gib({"used_gb": True}, "used") == "н/д"

    manager = MonitoringManager.__new__(MonitoringManager)
    manager.alerts = {}
    alerts = manager.check_alerts(
        {
            "cpu": {"temp_c": float("inf")},
            "gpu": {"temp_c": float("nan")},
        }
    )
    assert alerts == []

    hot_alerts = manager.check_alerts({"cpu": {"temp_c": 91.2}, "gpu": {"temp_c": 70.0}})
    assert len(hot_alerts) == 1
    assert "91°C" in hot_alerts[0]

    manager.mqtt = SimpleNamespace(
        health=SimpleNamespace(
            evaluate_pc_state=lambda telemetry_age=None: SimpleNamespace(
                state="UNREACHABLE",
                label="Недоступен",
                reason="Нет связи",
                system_status="offline",
                desktop_status="offline",
                esp_status="offline",
            )
        )
    )
    manager.latest_telemetry = {"ts": float("inf"), "os": "windows"}
    manager.latest_received_at = 0.0
    text = manager.dashboard_text()
    assert "Недоступен" in text
    assert "Последняя телеметрия получена" not in text
    assert "inf" not in text.lower()


def test_history_insert_same_second_merges_fields_without_overwriting_existing_values(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.db")
    ts_val = int(time.time()) - 10

    history.insert(
        {
            "ts": ts_val,
            "host": "desktop-agent",
            "cpu": {"load_percent": 25.0, "temp_c": 52.0},
            "gpu": {"load_percent": 40.0, "temp_c": 61.0, "power_w": 110.0},
            "memory": {"used_percent": 48.5},
            "idle_seconds": 12,
            "user_active": True,
        }
    )

    # Partial payload in the same second (e.g. from system agent) must preserve existing metrics and user_active.
    history.insert(
        {
            "ts": ts_val,
            "host": "",
            "cpu": {"load_percent": 31.0},
            "network": {"download_mbps": 15.5},
        }
    )

    with contextlib.closing(sqlite3.connect(history.path)) as conn:
        merged = conn.execute(
            "SELECT host, cpu_load, cpu_temp, gpu_load, gpu_temp, gpu_power, "
            "ram_percent, download_mbps, idle_seconds, user_active "
            "FROM telemetry WHERE ts = ?",
            (ts_val,),
        ).fetchone()

    assert merged == ("desktop-agent", 31.0, 52.0, 40.0, 61.0, 110.0, 48.5, 15.5, 12, 1)

    # Explicit user_active=False in the same second still updates user_active cleanly.
    history.insert({"ts": ts_val, "host": "workstation", "user_active": False})
    with contextlib.closing(sqlite3.connect(history.path)) as conn:
        updated = conn.execute(
            "SELECT host, gpu_temp, user_active FROM telemetry WHERE ts = ?",
            (ts_val,),
        ).fetchone()
    assert updated == ("workstation", 61.0, 0)


def test_history_insert_sanitizes_string_float_ts_and_string_values(tmp_path):
    """Verify history insert safely handles string float ts and non-dict payload structures without crashing."""
    from vds_bot.history import TelemetryHistory

    db_path = tmp_path / "telemetry_test.db"
    hm = TelemetryHistory(str(db_path))

    now_ts = int(time.time())
    # String float timestamp, non-dict cpu, disks string
    bad_payload = {
        "ts": f"{now_ts}.5",
        "host": "test-pc",
        "cpu": "N/A",
        "gpu": None,
        "memory": "bad_memory",
        "disks": "N/A",
        "network": {},
        "idle_seconds": 10,
        "user_active": True,
    }

    # Should not raise ValueError or AttributeError
    hm.insert(bad_payload)

    with hm.lock, contextlib.closing(hm._connect()) as conn:
        row = conn.execute("SELECT ts, host, cpu_load FROM telemetry WHERE ts = ?", (now_ts,)).fetchone()
        assert row is not None
        assert row[0] == now_ts
        assert row[1] == "test-pc"
        assert row[2] is None

def test_history_render_chart_handles_future_clock_skew(tmp_path):
    """Verify render_chart expands bucket range properly even if DB timestamps are in future relative to VDS."""
    from vds_bot.history import TelemetryHistory

    db_path = tmp_path / "skew_test.db"
    hm = TelemetryHistory(str(db_path))

    # Insert two timestamps slightly in the future relative to VDS time.time()
    future_now = int(time.time()) + 180
    hm.insert({"ts": future_now - 60, "cpu": {"load_percent": 15}})
    hm.insert({"ts": future_now, "cpu": {"load_percent": 25}})

    mock_fig = MagicMock()
    mock_axes = [MagicMock() for _ in range(4)]
    mock_plt = MagicMock()
    mock_plt.subplots.return_value = (mock_fig, mock_axes)

    def fake_savefig(buf, *args, **kwargs):
        buf.write(b"FAKE_PNG_BYTES")

    mock_fig.savefig.side_effect = fake_savefig

    with patch("vds_bot.history.HAS_MATPLOTLIB", True), \
         patch("vds_bot.history.plt", mock_plt, create=True), \
         patch("vds_bot.history.mdates", MagicMock(), create=True):
        chart_png, points_count = hm.render_chart(3600, "Тест")
        assert chart_png == b"FAKE_PNG_BYTES"
        assert points_count >= 2
        # Verify times array passed to plot was not empty
        assert mock_axes[0].plot.called
        plot_times = mock_axes[0].plot.call_args[0][0]
        assert len(plot_times) >= 2


def test_history_render_chart_returns_measured_point_count_excluding_empty_buckets(tmp_path):
    from vds_bot.history import TelemetryHistory

    hm = TelemetryHistory(tmp_path / "sparse.db")
    now = int(time.time())
    with patch("vds_bot.history.time.time", return_value=float(now)):
        hm.insert({"ts": now - 1800, "cpu": {"load_percent": 12.0}})
        hm.insert({"ts": now - 120, "cpu": {"load_percent": 34.0}})

        mock_fig = MagicMock()
        mock_axes = [MagicMock() for _ in range(4)]
        mock_plt = MagicMock()
        mock_plt.subplots.return_value = (mock_fig, mock_axes)
        mock_fig.savefig.side_effect = lambda buf, *args, **kwargs: buf.write(b"PNG")

        with patch("vds_bot.history.HAS_MATPLOTLIB", True), \
             patch("vds_bot.history.plt", mock_plt, create=True), \
             patch("vds_bot.history.mdates", MagicMock(), create=True):
            chart_bytes, point_count = hm.render_chart(3600, "1 час")

    assert chart_bytes == b"PNG"
    assert point_count == 2
    plot_times = mock_axes[0].plot.call_args[0][0]
    assert len(plot_times) > point_count


def test_history_insert_stores_null_when_drive_c_missing(tmp_path):
    from vds_bot.history import TelemetryHistory

    hm = TelemetryHistory(tmp_path / "disks.db")
    hm.insert({
        "ts": time.time(),
        "disks": [{"drive": "D:", "used_percent": 93.2}],
    })
    with contextlib.closing(hm._connect()) as conn:
        row = conn.execute("SELECT disk_c_percent FROM telemetry").fetchone()
    assert row[0] is None


def test_history_rejects_far_future_ts_and_bounds_rows_upper_limit(tmp_path):
    """Verify far-future telemetry timestamps are clamped and excluded from bounded rows()."""
    from vds_bot.history import TelemetryHistory

    hm = TelemetryHistory(tmp_path / "future_guard.db")
    now = int(time.time())
    with patch("vds_bot.history.time.time", return_value=float(now)):
        hm.insert({"ts": now + 10000, "cpu": {"load_percent": 50.0}})
        with contextlib.closing(hm._connect()) as conn:
            stored_ts = conn.execute("SELECT ts FROM telemetry").fetchone()[0]
            assert stored_ts == now

            # Even if a bogus future row was already in SQLite, rows() caps upper limit to now + 300
            conn.execute("INSERT INTO telemetry (ts, cpu_load) VALUES (?, ?)", (now + 7200, 99.0))
            conn.commit()
        fetched = hm.rows(3600)
        assert all(r[0] <= now + 300 for r in fetched)
