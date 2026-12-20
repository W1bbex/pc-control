from __future__ import annotations

import io
import math
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from .tz import MOSCOW

_MIN_VALID_TS = 0
_MAX_VALID_TS = 4_102_444_800

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

_CHART_LOCK = threading.Lock()


class TelemetryHistory:
    def __init__(self, path: Path, retention_days: int = 90):
        self.path = Path(path)
        self.retention_days = retention_days
        self.lock = threading.Lock()
        self.last_cleanup: float = 0.0
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            with conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry (
                        ts INTEGER PRIMARY KEY,
                        host TEXT,
                        cpu_load REAL,
                        cpu_temp REAL,
                        gpu_load REAL,
                        gpu_temp REAL,
                        gpu_power REAL,
                        ram_percent REAL,
                        disk_c_percent REAL,
                        download_mbps REAL,
                        upload_mbps REAL,
                        idle_seconds INTEGER,
                        user_active INTEGER
                    )
                    """
                )
        finally:
            conn.close()

    @staticmethod
    def _number(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _idle_seconds(value):
        if value is None or isinstance(value, bool):
            return None
        if not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value):
            return None
        try:
            idle = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if idle < -(2**63) or idle > (2**63 - 1):
            return None
        return idle

    @staticmethod
    def _sanitize_ts(raw_ts):
        fallback = int(time.time())
        if raw_ts is None or isinstance(raw_ts, bool):
            return fallback
        try:
            ts_val = float(raw_ts)
        except (TypeError, ValueError, OverflowError):
            return fallback
        if not math.isfinite(ts_val):
            return fallback
        if ts_val < _MIN_VALID_TS or ts_val > min(_MAX_VALID_TS, fallback + 300):
            return fallback
        return int(ts_val)

    def insert(self, payload):
        def _get_dict(obj, key):
            val = obj.get(key) if isinstance(obj, dict) else None
            return val if isinstance(val, dict) else {}

        cpu = _get_dict(payload, "cpu")
        gpu = _get_dict(payload, "gpu")
        memory = _get_dict(payload, "memory")
        network = _get_dict(payload, "network")
        disks_raw = payload.get("disks") if isinstance(payload, dict) else []
        disks = [d for d in disks_raw if isinstance(d, dict)] if isinstance(disks_raw, list) else []

        disk_c = next(
            (
                disk
                for disk in disks
                if str(disk.get("drive", "")).upper().startswith("C:")
            ),
            {},
        )

        raw_ts = payload.get("ts") if isinstance(payload, dict) else None
        if raw_ts is None and isinstance(payload, dict):
            raw_ts = payload.get("timestamp")
        ts_val = self._sanitize_ts(raw_ts)

        raw_user_active = payload.get("user_active") if isinstance(payload, dict) else None
        user_active_explicit = None if raw_user_active is None else (1 if raw_user_active else 0)

        row = (
            ts_val,
            str((payload.get("host") if isinstance(payload, dict) else "") or ""),
            self._number(cpu.get("load_percent")),
            self._number(cpu.get("temp_c")),
            self._number(gpu.get("load_percent")),
            self._number(gpu.get("temp_c")),
            self._number(gpu.get("power_w")),
            self._number(memory.get("used_percent")),
            self._number(disk_c.get("used_percent")),
            self._number(network.get("download_mbps")),
            self._number(network.get("upload_mbps")),
            self._idle_seconds(payload.get("idle_seconds") if isinstance(payload, dict) else None),
            0 if user_active_explicit is None else user_active_explicit,
        )

        with self.lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO telemetry (
                            ts, host, cpu_load, cpu_temp, gpu_load, gpu_temp,
                            gpu_power, ram_percent, disk_c_percent,
                            download_mbps, upload_mbps, idle_seconds, user_active
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(ts) DO UPDATE SET
                            host = CASE WHEN excluded.host != '' THEN excluded.host ELSE telemetry.host END,
                            cpu_load = COALESCE(excluded.cpu_load, telemetry.cpu_load),
                            cpu_temp = COALESCE(excluded.cpu_temp, telemetry.cpu_temp),
                            gpu_load = COALESCE(excluded.gpu_load, telemetry.gpu_load),
                            gpu_temp = COALESCE(excluded.gpu_temp, telemetry.gpu_temp),
                            gpu_power = COALESCE(excluded.gpu_power, telemetry.gpu_power),
                            ram_percent = COALESCE(excluded.ram_percent, telemetry.ram_percent),
                            disk_c_percent = COALESCE(excluded.disk_c_percent, telemetry.disk_c_percent),
                            download_mbps = COALESCE(excluded.download_mbps, telemetry.download_mbps),
                            upload_mbps = COALESCE(excluded.upload_mbps, telemetry.upload_mbps),
                            idle_seconds = COALESCE(excluded.idle_seconds, telemetry.idle_seconds),
                            user_active = CASE
                                WHEN ? IS NOT NULL THEN excluded.user_active
                                ELSE telemetry.user_active
                            END
                        """,
                        (*row, user_active_explicit),
                    )
            finally:
                conn.close()

        if time.time() - self.last_cleanup > 86400:
            self.cleanup()

    def cleanup(self):
        cutoff = int(time.time()) - self.retention_days * 86400
        with self.lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM telemetry WHERE ts < ?", (cutoff,))
                    conn.execute("PRAGMA optimize")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        self.last_cleanup = time.time()

    @staticmethod
    def _bucket_size(period_seconds):
        if period_seconds <= 6 * 3600:
            return 60
        if period_seconds <= 2 * 86400:
            return 300
        if period_seconds <= 14 * 86400:
            return 1800
        return 7200

    def rows(self, period_seconds):
        period = max(1, int(period_seconds))
        now_sec = int(time.time())
        start = max(_MIN_VALID_TS, now_sec - period)
        end = now_sec + 300
        bucket = self._bucket_size(period)
        with self.lock:
            conn = self._connect()
            try:
                return conn.execute(
                    """
                    SELECT
                        (ts / ?) * ? AS bucket_ts,
                        AVG(cpu_load),
                        AVG(cpu_temp),
                        AVG(gpu_load),
                        AVG(gpu_temp),
                        AVG(gpu_power),
                        AVG(ram_percent),
                        AVG(disk_c_percent),
                        AVG(download_mbps),
                        AVG(upload_mbps),
                        AVG(user_active)
                    FROM telemetry
                    WHERE ts >= ? AND ts <= ?
                    GROUP BY bucket_ts
                    ORDER BY bucket_ts
                    """,
                    (bucket, bucket, start, end),
                ).fetchall()
            finally:
                conn.close()

    def stats(self):
        with self.lock:
            conn = self._connect()
            try:
                count, first_ts, last_ts = conn.execute(
                    "SELECT COUNT(*), MIN(ts), MAX(ts) FROM telemetry"
                ).fetchone()
                online_seconds, active_seconds = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(
                            CASE
                                WHEN delta BETWEEN 1 AND 60 THEN delta
                                ELSE 0
                            END
                        ), 0),
                        COALESCE(SUM(
                            CASE
                                WHEN user_active = 1 AND delta BETWEEN 1 AND 60
                                THEN delta
                                ELSE 0
                            END
                        ), 0)
                    FROM (
                        SELECT
                            user_active,
                            LEAD(ts) OVER (ORDER BY ts) - ts AS delta
                        FROM telemetry
                        WHERE ts BETWEEN ? AND ?
                    )
                    """,
                    (max(_MIN_VALID_TS, int(time.time()) - 86400), _MAX_VALID_TS),
                ).fetchone()
                return {
                    "count": count or 0,
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "online_seconds_24h": int(online_seconds or 0),
                    "active_seconds_24h": int(active_seconds or 0),
                }
            finally:
                conn.close()

    @staticmethod
    def _finite_or_none(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None

    def render_chart(self, period_seconds, title):
        if not HAS_MATPLOTLIB:
            raise RuntimeError("Компонент matplotlib не установлен")
        rows = [
            row
            for row in self.rows(period_seconds)
            if isinstance(row[0], int) and _MIN_VALID_TS <= row[0] <= _MAX_VALID_TS
        ]
        if len(rows) < 2:
            raise ValueError("Недостаточно данных: подожди хотя бы пару минут")

        bucket = self._bucket_size(period_seconds)
        row_by_time = {row[0]: row for row in rows}
        first_bucket = rows[0][0]
        now_bucket = min(_MAX_VALID_TS, (int(time.time()) // bucket) * bucket)
        last_bucket = min(_MAX_VALID_TS, max(rows[-1][0], now_bucket))

        # Protect against unbounded range expansion and MemoryError on skewed/negative timestamps
        expected_min = max(_MIN_VALID_TS, now_bucket - max(int(period_seconds), bucket * 2))
        first_bucket = max(first_bucket, expected_min, _MIN_VALID_TS)
        total_buckets = (last_bucket - first_bucket) // bucket if bucket > 0 else 0
        if total_buckets > 2500:
            first_bucket = max(_MIN_VALID_TS, last_bucket - (2500 * bucket))

        rows = [
            row_by_time.get(
                timestamp,
                (
                    timestamp,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            )
            for timestamp in range(first_bucket, last_bucket + bucket, bucket)
        ]

        measured_points = sum(1 for row in rows if row[0] in row_by_time)
        times = [
            datetime.fromtimestamp(row[0], MOSCOW)
            for row in rows
        ]

        with _CHART_LOCK:
            plt.style.use("dark_background")
            figure, axes = plt.subplots(
                4,
                1,
                figsize=(12, 10),
                sharex=True,
                constrained_layout=True,
            )
            try:
                figure.patch.set_facecolor("#111827")
                figure.suptitle(
                    f"PC CONTROL — {title}",
                    fontsize=17,
                    fontweight="bold",
                )

                for axis in axes:
                    axis.set_facecolor("#111827")
                    axis.grid(True, color="#334155", alpha=0.45)
                    axis.spines[:].set_color("#475569")

                axes[0].plot(times, [self._finite_or_none(row[1]) for row in rows], label="CPU", color="#22d3ee")
                axes[0].plot(times, [self._finite_or_none(row[3]) for row in rows], label="GPU", color="#a78bfa")
                axes[0].fill_between(
                    times,
                    0,
                    [100 if (self._finite_or_none(row[10]) or 0) >= 0.5 else 0 for row in rows],
                    color="#22c55e",
                    alpha=0.08,
                    label="Пользователь активен",
                )
                axes[0].fill_between(
                    times,
                    0,
                    [100 if row[0] in row_by_time else 0 for row in rows],
                    color="#38bdf8",
                    alpha=0.04,
                    label="Есть телеметрия",
                )
                axes[0].set_ylabel("Нагрузка, %")
                axes[0].set_ylim(0, 105)
                axes[0].legend(loc="upper left", ncol=4)

                axes[1].plot(
                    times,
                    [self._finite_or_none(row[2]) for row in rows],
                    label="CPU",
                    color="#fb923c",
                )
                axes[1].plot(
                    times,
                    [self._finite_or_none(row[4]) for row in rows],
                    label="GPU",
                    color="#f43f5e",
                )
                axes[1].set_ylabel("Температура, °C")
                axes[1].legend(loc="upper left", ncol=2)

                axes[2].plot(
                    times,
                    [self._finite_or_none(row[6]) for row in rows],
                    label="RAM",
                    color="#34d399",
                )
                axes[2].plot(
                    times,
                    [self._finite_or_none(row[7]) for row in rows],
                    label="Диск C:",
                    color="#facc15",
                )
                axes[2].set_ylabel("Использовано, %")
                axes[2].set_ylim(0, 105)
                axes[2].legend(loc="upper left", ncol=2)

                axes[3].plot(
                    times,
                    [self._finite_or_none(row[8]) for row in rows],
                    label="Скачивание",
                    color="#38bdf8",
                )
                axes[3].plot(
                    times,
                    [self._finite_or_none(row[9]) for row in rows],
                    label="Отдача",
                    color="#f472b6",
                )
                axes[3].set_ylabel("Сеть, Мбит/с")
                axes[3].legend(loc="upper left", ncol=2)

                locator = mdates.AutoDateLocator(minticks=4, maxticks=10)
                axes[3].xaxis.set_major_locator(locator)
                axes[3].xaxis.set_major_formatter(
                    mdates.ConciseDateFormatter(locator, tz=MOSCOW)
                )

                output = io.BytesIO()
                figure.savefig(
                    output,
                    format="png",
                    dpi=130,
                    facecolor=figure.get_facecolor(),
                )
                output.seek(0)
                return output.getvalue(), measured_points
            finally:
                plt.close(figure)
