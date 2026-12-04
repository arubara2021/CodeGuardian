"""Zero-token provider account health tests.

Every test drives the real adapter through an ``httpx.MockTransport``, so no
test touches the network. Each test also asserts that no completion endpoint
was contacted, which is the zero-spend guarantee.
"""

from __future__ import annotations

import json

import httpx
import pytest
from codeguardian.core.providers import account as account_module
from codeguardian.core.providers import model_registry as registry_module
from codeguardian.core.providers.account import probe_account, probe_all_accounts


class _Recorder:
    """MockTransport handler that records every request path."""

    def __init__(self, handler):
        self.paths: list[str] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return self._handler(request)


def _models_ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}]})


def _assert_no_spend(paths: list[str]) -> None:
    assert not any("completions" in p or "messages" in p for p in paths), paths


@pytest.mark.asyncio
async def test_valid_key_probes_models_without_spending_tokens(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-valid")
    rec = _Recorder(_models_ok)
    health = await probe_account("groq", transport=httpx.MockTransport(rec))
    assert health.status == "valid"
    assert health.model_count == 2
    assert health.key_source == "env"
    assert health.key_present is True
    assert rec.paths == ["/openai/v1/models"]
    _assert_no_spend(rec.paths)
    assert "test-key-valid" not in json.dumps(health.to_dict())


@pytest.mark.asyncio
async def test_rejected_key_reports_invalid(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-bad")
    rec = _Recorder(
        lambda _r: httpx.Response(401, json={"error": {"message": "invalid_api_key"}})
    )
    health = await probe_account("groq", transport=httpx.MockTransport(rec))
    assert health.status == "invalid"
    assert health.model_count is None
    _assert_no_spend(rec.paths)


@pytest.mark.asyncio
async def test_absent_key_makes_no_http_call(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    rec = _Recorder(_models_ok)
    health = await probe_account("groq", transport=httpx.MockTransport(rec))
    assert health.status == "absent"
    assert health.key_present is False
    assert rec.paths == []


@pytest.mark.asyncio
async def test_rate_limited_key_is_still_valid(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-throttled")
    rec = _Recorder(lambda _r: httpx.Response(429, json={"error": "slow down"}))
    health = await probe_account("groq", transport=httpx.MockTransport(rec))
    assert health.status == "valid"
    _assert_no_spend(rec.paths)


@pytest.mark.asyncio
async def test_groq_balance_is_explicitly_unavailable(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-valid")
    rec = _Recorder(_models_ok)
    health = await probe_account("groq", transport=httpx.MockTransport(rec))
    assert health.capability.balance_supported is False
    assert health.balance.available is False
    assert health.balance.total is None
    assert "groq" in (health.balance.reason or "")


@pytest.mark.asyncio
async def test_deepseek_balance_is_read_verbatim(monkeypatch):
    monkeypatch.setattr(registry_module, "get_api_key", lambda _n: "test-ds-key")
    monkeypatch.setattr(account_module, "get_api_key", lambda _n: "test-ds-key")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "deepseek-chat"}]})
        if request.url.path == "/user/balance":
            return httpx.Response(
                200,
                json={
                    "is_available": True,
                    "balance_infos": [
                        {
                            "currency": "USD",
                            "total_balance": "1.10",
                            "granted_balance": "0.00",
                            "topped_up_balance": "1.10",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={})

    rec = _Recorder(handler)
    health = await probe_account("deepseek", transport=httpx.MockTransport(rec))
    assert health.status == "valid"
    assert health.balance.available is True
    assert health.balance.total == pytest.approx(1.10)
    assert health.balance.currency == "USD"
    assert health.balance.account_usable is True
    assert "/user/balance" in rec.paths
    _assert_no_spend(rec.paths)
    assert "test-ds-key" not in json.dumps(health.to_dict())


@pytest.mark.asyncio
async def test_offline_probe_reports_unchecked_without_network(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-valid")
    rec = _Recorder(_models_ok)
    health = await probe_account(
        "groq", transport=httpx.MockTransport(rec), probe=False
    )
    assert health.status == "unchecked"
    assert rec.paths == []


@pytest.mark.asyncio
async def test_probe_all_covers_every_provider_in_sorted_order(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    rec = _Recorder(_models_ok)
    rows = await probe_all_accounts(transport=httpx.MockTransport(rec), probe=False)
    names = [row.provider for row in rows]
    assert names == sorted(names)
    assert {"groq", "anthropic", "openai", "deepseek"} <= set(names)
    assert rec.paths == []
