"""Behavioral tests for core.antigravity.quota_client and core.antigravity.quota_cache."""

from __future__ import annotations

import io
import json
import time
import urllib.error
from dataclasses import replace
from pathlib import Path

import pytest

from core.antigravity import quota_cache, quota_client, quota_view
from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary, TokenData


def _make_account(
    email: str = "user@example.com",
    *,
    access_token: str = "at-1",
    refresh_token: str = "rt-1",
    expiry_offset: int = 3600,
    project_id: str | None = "proj-1",
    quota: QuotaSummary | None = None,
) -> AccountRecord:
    return AccountRecord(
        id=f"id-{email}",
        email=email,
        name="User",
        token=TokenData(
            access_token=access_token,
            refresh_token=refresh_token,
            expiry_timestamp=int(time.time()) + expiry_offset,
            project_id=project_id,
        ),
        quota=quota,
    )


class _FakeResp:
    def __init__(self, status: int, body: dict | str) -> None:
        self.status = status
        raw = json.dumps(body) if isinstance(body, dict) else body
        self._data = raw.encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        return self._data if n < 0 else self._data[:n]

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *args: object) -> None:
        pass


def _http_error(code: int, text: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://example.test", code, text, {}, io.BytesIO(text.encode("utf-8"))
    )


@pytest.mark.parametrize(
    ("load_data", "expected"),
    [
        ({"paidTier": {"name": "Google AI Ultra Trial", "id": "ultra"}}, "ultra-trial"),
        ({"paidTier": {"name": "Pro", "upgradeSubscriptionText": "Start pro trial"}}, "pro-trial"),
        ({"paidTier": {"id": "g1-ultra-tier"}}, "ultra"),
        ({"paidTier": {"id": "g1-pro-tier"}}, "pro"),
        ({"currentTier": {"id": "free-tier"}}, "free"),
        ({"paidTier": {"id": "unknown"}, "currentTier": {"id": "standard-tier"}}, "unknown"),
        ({}, ""),
        ({"paidTier": {"name": " ", "id": " "}}, ""),
    ],
)
def test_extract_tier_variants(load_data: dict, expected: str) -> None:
    assert quota_client._extract_tier(load_data) == expected


def test_fetch_project_context_handles_fallback_401_and_400() -> None:
    calls: list[str] = []

    def opener_fallback(req, timeout=15.0):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.URLError("dns")
        if len(calls) == 2:
            raise _http_error(503, "busy")
        return _FakeResp(200, {"cloudaicompanionProject": "proj-x", "paidTier": {"id": "g1-pro-tier"}})

    proj, tier = quota_client.fetch_project_context("tok", opener=opener_fallback)
    assert proj == "proj-x"
    assert tier == "pro"
    assert len(calls) == 3

    with pytest.raises(PermissionError, match="UNAUTHORIZED"):
        quota_client.fetch_project_context("tok", opener=lambda req, timeout=15.0: (_ for _ in ()).throw(_http_error(401)))

    bad_calls = 0

    def opener_400(req, timeout=15.0):
        nonlocal bad_calls
        bad_calls += 1
        raise _http_error(400, "bad")

    with pytest.raises(RuntimeError, match="HTTP 400"):
        quota_client.fetch_project_context("tok", opener=opener_400)
    assert bad_calls == 1


def test_parse_models_and_quota_summary_filters_invalid_entries() -> None:
    models = quota_client._parse_models_response(
        {
            "models": {
                "good": {"quotaInfo": {"remainingFraction": 0.75, "resetTime": "2026-12-20T00:00:00Z"}, "displayName": "G"},
                "bool_frac": {"quotaInfo": {"remainingFraction": True}},
                "bad_info": "nope",
                "no_qinfo": {},
            }
        }
    )
    assert list(models) == ["good"]
    assert models["good"]["percentage"] == 75
    assert quota_client._parse_models_response({"models": []}) == {}

    buckets = quota_client._parse_quota_summary(
        {
            "groups": [
                "not-dict",
                {
                    "displayName": "Gemini",
                    "buckets": [
                        "not-dict",
                        {"bucketId": "b1", "window": "5h", "remainingFraction": 1.5, "resetTime": "r1"},
                        {"bucketId": "b2", "remainingFraction": False},
                    ],
                },
            ]
        }
    )
    assert len(buckets) == 1
    assert buckets[0].remaining_fraction == 1.0
    assert buckets[0].group_name == "Gemini"


def test_fetch_account_quota_refreshes_expired_and_retries_401_and_403() -> None:
    acc = _make_account(expiry_offset=-10, project_id="p1")
    refreshed_tokens: list[str] = []
    seen_bodies: list[dict] = []

    def refresher(tok: TokenData) -> TokenData:
        refreshed_tokens.append(tok.access_token)
        return replace(tok, access_token="at-fresh", expiry_timestamp=int(time.time()) + 3600)

    def opener(req, timeout=15.0):
        body = json.loads(req.data.decode("utf-8"))
        seen_bodies.append(body)
        if "loadCodeAssist" in req.full_url:
            return _FakeResp(200, {"cloudaicompanionProject": "p2", "paidTier": {"id": "g1-pro-tier"}})
        if "fetchAvailableModels" in req.full_url:
            if body.get("project") == "p2":
                raise _http_error(403, "no project")
            return _FakeResp(200, {"models": {"m": {"quotaInfo": {"remainingFraction": 0.5}}}})
        return _FakeResp(
            200,
            {"groups": [{"displayName": "G", "buckets": [{"bucketId": "b1", "window": "5h", "remainingFraction": 0.5}]}]},
        )

    new_acc, summary = quota_client.fetch_account_quota(acc, refresher=refresher, opener=opener)
    assert refreshed_tokens == ["at-1"]
    assert new_acc.token.project_id == "p2"
    assert summary.subscription_tier == "pro"
    assert summary.is_forbidden is False
    assert len(summary.buckets) == 1

    # 401 on valid token triggers single refresh + retry
    acc_valid = _make_account(expiry_offset=3600, project_id=None)
    attempt = 0

    def opener_401_then_ok(req, timeout=15.0):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise _http_error(401, "expired")
        if "loadCodeAssist" in req.full_url:
            return _FakeResp(200, {})
        if "fetchAvailableModels" in req.full_url:
            raise _http_error(403, "forbidden")
        return _FakeResp(200, {})

    _, summary2 = quota_client.fetch_account_quota(acc_valid, refresher=refresher, opener=opener_401_then_ok)
    assert summary2.is_forbidden is True
    assert summary2.subscription_tier == "restricted"


def test_refresh_all_quotas_empty_partial_errors_and_cache_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert quota_client.refresh_all_quotas([]) == ([], {})

    cache_file = tmp_path / "quota_cache.json"
    monkeypatch.setenv("AG_QUOTA_CACHE", str(cache_file))

    ok_acc = _make_account("ok@example.com")
    bad_acc = _make_account("bad@example.com")

    def opener(req, timeout=15.0):
        if "fetchAvailableModels" in req.full_url:
            return _FakeResp(200, {"models": {"m": {"quotaInfo": {"remainingFraction": 0.9}}}})
        if "loadCodeAssist" in req.full_url:
            return _FakeResp(200, {"paidTier": {"id": "g1-pro-tier"}})
        return _FakeResp(200, {"groups": []})

    def failing_refresher(tok: TokenData) -> TokenData:
        raise RuntimeError("boom")

    bad_acc = replace(bad_acc, token=replace(bad_acc.token, expiry_timestamp=int(time.time()) - 10))
    updated, errors = quota_client.refresh_all_quotas(
        [ok_acc, bad_acc],
        refresher=failing_refresher,
        opener=opener,
        persist_cache=True,
    )
    assert "bad@example.com" in errors
    assert "ok@example.com" not in errors
    assert cache_file.is_file()
    loaded = quota_cache.load_quota_cache()
    assert "ok@example.com" in loaded
    assert updated[0].quota is not None


def test_send_warmup_ping_stream_fallback_and_errors() -> None:
    acc = _make_account(expiry_offset=-10, project_id=None)
    calls: list[str] = []

    def refresher(tok: TokenData) -> TokenData:
        return replace(tok, access_token="at-new", expiry_timestamp=int(time.time()) + 3600)

    def opener(req, timeout=25.0):
        calls.append(req.full_url)
        if "loadCodeAssist" in req.full_url:
            return _FakeResp(200, {"cloudaicompanionProject": "proj-w"})
        if ":streamGenerateContent" in req.full_url and req.headers.get("Authorization") == "Bearer at-new":
            raise urllib.error.URLError("timeout")
        return _FakeResp(200, {"ok": True})

    res = quota_client.send_warmup_ping(
        acc, model="gemini-2.5-flash", prompt_word="hi", refresher=refresher, opener=opener
    )
    assert res["status"] == 200
    assert res["account"].token.project_id == "proj-w"
    assert any(":generateContent" in u for u in calls)

    # 429 aborts immediately without trying secondary endpoints
    attempts = 0

    def opener_429(req, timeout=25.0):
        nonlocal attempts
        attempts += 1
        raise _http_error(429, "rate limited")

    with pytest.raises(RuntimeError, match="HTTP 429"):
        quota_client.send_warmup_ping(
            _make_account(project_id="p"), model="m", prompt_word="w", refresher=refresher, opener=opener_429
        )
    assert attempts == 1

    # 401 inside warmup triggers refresh + retry
    tok_calls = 0

    def opener_401(req, timeout=25.0):
        nonlocal tok_calls
        tok_calls += 1
        if tok_calls == 1:
            raise _http_error(401, "unauthorized")
        return _FakeResp(200, "data: ok\n")

    res401 = quota_client.send_warmup_ping(
        _make_account(project_id="p"), model="m", prompt_word="w", refresher=refresher, opener=opener_401
    )
    assert res401["status"] == 200
    assert tok_calls == 2


def test_quota_cache_save_load_corrupt_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_file = tmp_path / "qcache.json"
    monkeypatch.setenv("AG_QUOTA_CACHE", str(cache_file))
    assert quota_cache.get_quota_cache_path() == cache_file
    assert quota_cache.load_quota_cache() == {}

    cache_file.write_text("{bad json", encoding="utf-8")
    assert quota_cache.load_quota_cache(cache_file) == {}
    cache_file.write_text("[]", encoding="utf-8")
    assert quota_cache.load_quota_cache(cache_file) == {}

    bucket = QuotaBucket(
        bucket_id="b1", window="5h", remaining_fraction=0.6, reset_time="2026-12-20T00:00:00Z"
    )
    acc_with_quota = _make_account(
        "a@example.com",
        quota=QuotaSummary(subscription_tier="pro-trial", buckets=(bucket,), fetched_at=200),
    )
    acc_no_quota = _make_account("b@example.com")
    quota_cache.save_quota_cache([acc_with_quota, acc_no_quota], cache_file)

    stale_a = _make_account(
        "a@example.com",
        quota=QuotaSummary(subscription_tier="pro", buckets=(), fetched_at=100),
    )
    newer_a = _make_account(
        "a@example.com",
        quota=QuotaSummary(subscription_tier="pro", buckets=(bucket,), fetched_at=300),
    )
    untracked = _make_account("c@example.com")
    merged = quota_cache.merge_quota_cache([stale_a, acc_no_quota, newer_a, untracked], cache_file)
    assert merged[0].quota is not None and merged[0].quota.fetched_at == 200
    assert merged[0].quota.subscription_tier == "pro-trial"
    assert merged[1].quota is None
    assert merged[2].quota is not None and merged[2].quota.subscription_tier == "pro-trial"
    assert merged[3].quota is None


def test_quota_view_fallback_gemini_bucket() -> None:
    now = 1_700_000_000.0
    # Preferred model with remaining_fraction and <= 6h reset maps to 5h bucket
    q_5h = QuotaSummary(
        fetched_at=int(now),
        models={
            "gemini-4-hydrogen-medium": {
                "remaining_fraction": 0.42,
                "resetTime": "2023-11-15T00:00:00Z",  # +~1.8h from 22:13Z
            },
            "gemini-3-flash": {"remaining_fraction": 0.9},
        },
    )
    g5h, gwk = quota_view.fallback_gemini_bucket(q_5h, now)
    assert g5h is not None and gwk is None
    assert g5h.window == "5h"
    assert g5h.remaining_fraction == pytest.approx(0.42)

    # Non-image gemini fallback with percentage and > 6h reset maps to weekly bucket
    q_wk = QuotaSummary(
        fetched_at=int(now),
        models={
            "gemini-imagen-preview": {"percentage": 100},
            "gemini-experimental-pro": {
                "percentage": 120,
                "resetTime": "2023-11-18T00:00:00Z",
            },
        },
    )
    g5h, gwk = quota_view.fallback_gemini_bucket(q_wk, now)
    assert g5h is None and gwk is not None
    assert gwk.window == "weekly"
    assert gwk.remaining_fraction == pytest.approx(1.0)

    # Bool or malformed entries return (None, None)
    q_bad = QuotaSummary(
        fetched_at=int(now),
        models={"gemini-4-hydrogen-low": {"remaining_fraction": True, "percentage": False}},
    )
    assert quota_view.fallback_gemini_bucket(q_bad, now) == (None, None)


def test_quota_view_summarize_account_quotas() -> None:
    now = 1_700_000_000.0
    no_quota = quota_view.summarize_account_quotas(_make_account("empty@example.com"), now=now)
    assert no_quota == {"tier": "", "restricted": False, "g5h": None, "gwk": None, "p3_5h": None, "p3_wk": None}

    rich_acc = _make_account(
        "pro@example.com",
        quota=QuotaSummary(
            subscription_tier="Pro-Restricted",
            fetched_at=int(now),
            buckets=(
                QuotaBucket(bucket_id="g-5h", window="5h", remaining_fraction=1.0, reset_time=""),
                QuotaBucket(bucket_id="g-wk", window="7d", remaining_fraction=0.5, reset_time="2023-11-18T00:00:00Z"),
                QuotaBucket(bucket_id="3p-5h", window="5h", group_name="Claude", remaining_fraction=0.8, reset_time=""),
                QuotaBucket(bucket_id="other", window="weekly", group_name="3p", remaining_fraction=0.2, reset_time=""),
            ),
        ),
    )
    summary = quota_view.summarize_account_quotas(rich_acc, now=now)
    assert summary["tier"] == "Pro-Restricted"
    assert summary["restricted"] is True
    assert summary["g5h"]["ready"] is True
    assert summary["gwk"]["pct"] == 50
    assert summary["p3_5h"]["pct"] == 80
    assert summary["p3_wk"]["pct"] == 20

    # When buckets are empty, summary falls back to models dict
    model_only = _make_account(
        "models@example.com",
        quota=QuotaSummary(
            subscription_tier="free",
            fetched_at=int(now),
            models={"gemini-3-flash": {"percentage": 75, "resetTime": ""}},
        ),
    )
    ms = quota_view.summarize_account_quotas(model_only, now=now)
    assert ms["g5h"] is not None and ms["g5h"]["pct"] == 75
    assert ms["gwk"] is None


def test_quota_view_pick_warmup_model_and_candidates() -> None:
    now = 1_700_000_000.0
    preferred = quota_view.DEFAULT_WARMUP_MODEL

    assert quota_view.pick_warmup_model(_make_account("a@example.com")) == preferred
    assert (
        quota_view.pick_warmup_model(
            _make_account("a@example.com", quota=QuotaSummary(models={preferred: {}, "gemini-4-hydrogen-low": {}}))
        )
        == preferred
    )
    assert (
        quota_view.pick_warmup_model(
            _make_account("a@example.com", quota=QuotaSummary(models={"gemini-4-hydrogen-medium": {}, "gemini-3-flash": {}}))
        )
        == "gemini-4-hydrogen-medium"
    )
    assert (
        quota_view.pick_warmup_model(
            _make_account("a@example.com", quota=QuotaSummary(models={"gemini-3.5-flash-lite": {}, "gemini-custom": {}}))
        )
        == "gemini-3.5-flash-lite"
    )
    assert (
        quota_view.pick_warmup_model(
            _make_account("a@example.com", quota=QuotaSummary(models={"gemini-custom-pro": {}, "gemini-image": {}}))
        )
        == "gemini-custom-pro"
    )
    assert (
        quota_view.pick_warmup_model(
            _make_account("a@example.com", quota=QuotaSummary(models={"gemini-image": {}, "claude-sonnet": {}}))
        )
        == preferred
    )

    ready_both = _make_account(
        "ready@example.com",
        quota=QuotaSummary(
            subscription_tier="pro",
            fetched_at=int(now),
            buckets=(
                QuotaBucket(bucket_id="g-5h", window="5h", remaining_fraction=1.0, reset_time=""),
                QuotaBucket(bucket_id="g-wk", window="weekly", remaining_fraction=1.0, reset_time="2023-11-14T22:00:00Z"),
            ),
        ),
    )
    running_acc = _make_account(
        "busy@example.com",
        quota=QuotaSummary(
            subscription_tier="pro",
            fetched_at=int(now),
            buckets=(
                QuotaBucket(bucket_id="g-5h", window="5h", remaining_fraction=0.5, reset_time="2023-11-15T01:00:00Z"),
            ),
        ),
    )
    forbidden_acc = _make_account(
        "ban@example.com",
        quota=QuotaSummary(
            subscription_tier="pro",
            is_forbidden=True,
            fetched_at=int(now),
            buckets=(QuotaBucket(bucket_id="g-5h", window="5h", remaining_fraction=1.0, reset_time=""),),
        ),
    )
    inactive_acc = AccountRecord(
        id="id-inactive",
        email="off@example.com",
        name="Off",
        status="disabled",
        token=ready_both.token,
        quota=ready_both.quota,
    )
    pool = [ready_both, running_acc, forbidden_acc, inactive_acc]

    assert [(a.email, r) for a, r in quota_view.find_warmup_candidates(pool, now=now, scope="both")] == [
        ("ready@example.com", ["5h", "weekly"])
    ]
    assert [(a.email, r) for a, r in quota_view.find_warmup_candidates(pool, now=now, scope="5h")] == [
        ("ready@example.com", ["5h"])
    ]
    assert [(a.email, r) for a, r in quota_view.find_warmup_candidates(pool, now=now, scope="weekly")] == [
        ("ready@example.com", ["weekly"])
    ]
    unfiltered = quota_view.find_warmup_candidates(pool, skip_restricted=False, now=now, scope="5h")
    assert [a.email for a, _ in unfiltered] == ["ready@example.com", "ban@example.com", "off@example.com"]
