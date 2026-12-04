"""Cross-process single-instance ownership without starting a bot or network client."""

import multiprocessing
import os
import queue
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
    app = bot_mod.PcControlBotApp.__new__(bot_mod.PcControlBotApp)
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

