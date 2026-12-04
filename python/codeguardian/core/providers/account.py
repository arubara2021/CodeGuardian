"""Provider account health: credential validity, reachability, and balance.

``config doctor`` historically answered only "is a key configured", and it
answered with a different rule than the router uses. The registry resolves a
key strictly from the provider's declared ``api_key_source``, so a key sitting
in the environment for a ``keychain`` provider is invisible to the adapter
while doctor still reported "key configured". This module probes through the
*real adapter*, so its answer describes the credential a run will actually use.

Every probe is zero-token. Validity is established with the adapter's
``list_models()`` call, a GET on the provider's model catalogue that consumes
no completion budget. The test suite asserts no completion endpoint is ever
contacted.

Balance is capability-tiered and never fabricated. Groq, Anthropic, and
standard OpenAI keys expose no balance endpoint; those report
``available=False`` with the reason. DeepSeek publishes ``/user/balance`` on
its root origin, and that value is read verbatim. An unreachable provider
reports ``unknown``, not zero.

No key material is returned or logged. ``key_source`` names where the
credential came from; the credential itself never leaves this module.
"""

from __future__ import annotations

import asyncio
import importlib.resources
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from codeguardian.core.config import get_api_key
from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.plugins.permissions import (
    extract_hosts_from_url,
    model_inference_scope,
)

if TYPE_CHECKING:
    from codeguardian.core.providers.model_registry import ModelRegistry

__all__ = [
    "AccountHealth",
    "BalanceInfo",
    "ProviderCapability",
    "probe_account",
    "probe_all_accounts",
]

_DEFAULT_PROBE_TIMEOUT_S = 6.0

_INVALID_CODES = frozenset({ErrorCode.MODEL_AUTH_FAILED})
_UNREACHABLE_CODES = frozenset(
    {
        ErrorCode.NET_TIMEOUT,
        ErrorCode.NET_UNREACHABLE,
        ErrorCode.MODEL_UNAVAILABLE,
        ErrorCode.PROVIDER_UNAVAILABLE,
    }
)


@dataclass(frozen=True, slots=True)
class ProviderCapability:
    """What a provider's public API can actually tell us about an account."""

    balance_supported: bool = False
    balance_endpoint: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance_supported": self.balance_supported,
            "balance_endpoint": self.balance_endpoint,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class BalanceInfo:
    """A real account balance, or an explicit reason none is available."""

    available: bool = False
    currency: str | None = None
    total: float | None = None
    granted: float | None = None
    topped_up: float | None = None
    account_usable: bool | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "currency": self.currency,
            "total": self.total,
            "granted": self.granted,
            "topped_up": self.topped_up,
            "account_usable": self.account_usable,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class AccountHealth:
    """One provider's credential and balance state. Carries no key material."""

    provider: str
    adapter: str = ""
    key_source: str = ""
    key_present: bool = False
    status: str = "unknown"
    detail: str = ""
    latency_ms: int | None = None
    model_count: int | None = None
    probe_endpoint: str | None = None
    capability: ProviderCapability = field(default_factory=ProviderCapability)
    balance: BalanceInfo = field(default_factory=BalanceInfo)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "adapter": self.adapter,
            "key_source": self.key_source,
            "key_present": self.key_present,
            "status": self.status,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
            "model_count": self.model_count,
            "probe_endpoint": self.probe_endpoint,
            "capability": self.capability.to_dict(),
            "balance": self.balance.to_dict(),
        }


_CAPABILITIES: dict[str, ProviderCapability] = {
    "groq": ProviderCapability(
        False,
        None,
        "groq exposes no balance API; spend is tracked locally from prices",
    ),
    "anthropic": ProviderCapability(
        False, None, "anthropic exposes no balance API for standard keys"
    ),
    "openai": ProviderCapability(
        False,
        None,
        "openai balance requires an organization admin key, not a project key",
    ),
    "deepseek": ProviderCapability(True, "/user/balance", ""),
}

_UNKNOWN_CAPABILITY = ProviderCapability(
    False, None, "no balance endpoint is documented for this provider"
)


def capability_for(provider_name: str) -> ProviderCapability:
    """Return the documented account capability for ``provider_name``."""
    return _CAPABILITIES.get(provider_name, _UNKNOWN_CAPABILITY)


def _env_timeout() -> float:
    raw = os.environ.get("CODEGUARDIAN_ACCOUNT_TIMEOUT_S", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _DEFAULT_PROBE_TIMEOUT_S
        if value > 0:
            return value
    return _DEFAULT_PROBE_TIMEOUT_S


def _provider_table() -> dict[str, dict[str, Any]]:
    """Read the packaged provider connection table.

    ``ModelRegistry`` exposes no public accessor for its provider entries, and
    the balance probe needs the declared ``base_url`` and key source. Reading
    the same packaged resource the registry reads keeps this module honest
    about which credential the adapter will resolve, without editing a
    settled Phase 8 file.
    """
    try:
        resource = importlib.resources.files("codeguardian.core.providers").joinpath(
            "registry.json"
        )
        data = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    providers = data.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    table: dict[str, dict[str, Any]] = {}
    for name, entry in providers.items():
        if isinstance(entry, Mapping):
            table[str(name)] = {"name": str(name), **dict(entry)}
    return table


def _resolve_declared_key(entry: Mapping[str, Any]) -> str | None:
    """Resolve the key exactly as the registry's declared source dictates."""
    source = str(entry.get("api_key_source") or "")
    if source == "keychain":
        return get_api_key(str(entry.get("name") or ""))
    if source == "env":
        env_name = entry.get("api_key_env")
        if env_name:
            value = os.environ.get(str(env_name))
            return value or None
    return None


def _default_registry() -> ModelRegistry:
    from codeguardian.core.providers.model_registry import ModelRegistry

    return ModelRegistry.load()


def _root_origin(base_url: str) -> str:
    parts = urlsplit(base_url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _status_for_code(code: ErrorCode) -> str:
    if code in _INVALID_CODES:
        return "invalid"
    if code is ErrorCode.MODEL_RATE_LIMITED:
        # A 429 means the credential authenticated and was then throttled.
        return "valid"
    if code in _UNREACHABLE_CODES:
        return "unreachable"
    return "unknown"


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def _probe_balance(
    provider_name: str,
    entry: Mapping[str, Any],
    api_key: str | None,
    capability: ProviderCapability,
    *,
    transport: httpx.AsyncBaseTransport | None,
    timeout: float,
) -> BalanceInfo:
    if not capability.balance_supported or not capability.balance_endpoint:
        return BalanceInfo(False, reason=capability.note or "not supported")
    if not api_key:
        return BalanceInfo(False, reason="no credential to query balance with")
    origin = _root_origin(str(entry.get("base_url") or ""))
    if not origin:
        return BalanceInfo(False, reason="provider base_url is not a URL")
    url = origin + capability.balance_endpoint
    hosts = extract_hosts_from_url(origin)
    try:
        with model_inference_scope(hosts, provider_name=f"account:{provider_name}"):
            async with httpx.AsyncClient(
                timeout=timeout, transport=transport
            ) as client:
                response = await client.get(
                    url, headers={"Authorization": f"Bearer {api_key}"}
                )
    except (httpx.HTTPError, PermissionError, OSError) as exc:
        return BalanceInfo(False, reason=f"balance probe failed: {exc}")
    if response.status_code != 200:
        return BalanceInfo(
            False, reason=f"balance endpoint returned HTTP {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError:
        return BalanceInfo(False, reason="balance response was not JSON")
    if not isinstance(payload, Mapping):
        return BalanceInfo(False, reason="balance response was not an object")
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return BalanceInfo(False, reason="balance response carried no balance")
    first = infos[0]
    if not isinstance(first, Mapping):
        return BalanceInfo(False, reason="balance entry was not an object")
    total = _as_float(first.get("total_balance"))
    if total is None:
        return BalanceInfo(False, reason="balance entry had no readable total")
    usable = payload.get("is_available")
    return BalanceInfo(
        available=True,
        currency=str(first.get("currency") or "") or None,
        total=total,
        granted=_as_float(first.get("granted_balance")),
        topped_up=_as_float(first.get("topped_up_balance")),
        account_usable=bool(usable) if isinstance(usable, bool) else None,
    )


async def probe_account(
    provider_name: str,
    *,
    registry: ModelRegistry | None = None,
    provider_table: Mapping[str, Mapping[str, Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float | None = None,
    probe: bool = True,
) -> AccountHealth:
    """Report one provider's credential validity and balance, spending no tokens.

    ``probe=False`` skips all network access and reports presence only, which
    is what an offline ``doctor`` needs. ``transport`` is forwarded to the real
    adapter so tests can drive the probe without a network.
    """
    table = dict(provider_table) if provider_table is not None else _provider_table()
    entry = dict(table.get(provider_name) or {})
    capability = capability_for(provider_name)
    adapter_name = str(entry.get("adapter") or "")
    key_source = str(entry.get("api_key_source") or "")
    api_key = _resolve_declared_key(entry)
    base = AccountHealth(
        provider=provider_name,
        adapter=adapter_name,
        key_source=key_source,
        key_present=bool(api_key),
        capability=capability,
        balance=BalanceInfo(False, reason=capability.note or "not probed"),
    )
    if not entry:
        return AccountHealth(
            **{
                **_fields(base),
                "status": "unknown",
                "detail": f"provider {provider_name!r} is not in registry.json",
            }
        )
    if not probe:
        return AccountHealth(
            **{
                **_fields(base),
                "status": "unchecked" if api_key else "absent",
                "detail": (
                    "credential present; validity not probed (offline)"
                    if api_key
                    else "no credential resolved from declared source"
                ),
            }
        )
    if not api_key and key_source != "none":
        return AccountHealth(
            **{
                **_fields(base),
                "status": "absent",
                "detail": (
                    f"no credential resolved from {key_source!r} source; "
                    "the adapter will refuse this provider"
                ),
            }
        )

    resolved_registry = registry if registry is not None else _default_registry()
    budget = timeout if timeout is not None else _env_timeout()
    started = time.monotonic()
    try:
        adapter = resolved_registry.instantiate_provider(
            provider_name, transport=transport
        )
    except CodeGuardianError as exc:
        status = "absent" if exc.code is ErrorCode.MODEL_AUTH_FAILED else "unknown"
        return AccountHealth(
            **{**_fields(base), "status": status, "detail": exc.message}
        )
    list_method = getattr(adapter, "list_models", None)
    if list_method is None:
        return AccountHealth(
            **{
                **_fields(base),
                "status": "unknown",
                "detail": "adapter does not expose list_models()",
            }
        )
    try:
        models = await asyncio.wait_for(list_method(), timeout=budget)
    except CodeGuardianError as exc:
        return AccountHealth(
            **{
                **_fields(base),
                "status": _status_for_code(exc.code),
                "detail": exc.message,
                "latency_ms": _elapsed_ms(started),
            }
        )
    except TimeoutError:
        return AccountHealth(
            **{
                **_fields(base),
                "status": "unreachable",
                "detail": f"model catalogue probe timed out after {budget}s",
                "latency_ms": _elapsed_ms(started),
            }
        )
    except (httpx.HTTPError, PermissionError, OSError) as exc:
        return AccountHealth(
            **{
                **_fields(base),
                "status": "unreachable",
                "detail": f"model catalogue probe failed: {exc}",
                "latency_ms": _elapsed_ms(started),
            }
        )
    latency = _elapsed_ms(started)
    count = len(models)
    balance = await _probe_balance(
        provider_name,
        entry,
        api_key,
        capability,
        transport=transport,
        timeout=budget,
    )
    return AccountHealth(
        **{
            **_fields(base),
            "status": "valid",
            "detail": f"credential accepted; {count} model(s) reachable",
            "latency_ms": latency,
            "model_count": count,
            "probe_endpoint": str(entry.get("base_url") or "") or None,
            "balance": balance,
        }
    )


def _fields(health: AccountHealth) -> dict[str, Any]:
    return {
        "provider": health.provider,
        "adapter": health.adapter,
        "key_source": health.key_source,
        "key_present": health.key_present,
        "capability": health.capability,
        "balance": health.balance,
    }


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


async def probe_all_accounts(
    *,
    registry: ModelRegistry | None = None,
    provider_table: Mapping[str, Mapping[str, Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float | None = None,
    probe: bool = True,
    providers: tuple[str, ...] | None = None,
) -> tuple[AccountHealth, ...]:
    """Probe every configured provider concurrently, in sorted name order."""
    table = dict(provider_table) if provider_table is not None else _provider_table()
    names = tuple(sorted(providers)) if providers else tuple(sorted(table))
    if not names:
        return ()
    resolved_registry = registry if registry is not None else _default_registry()
    results = await asyncio.gather(
        *(
            probe_account(
                name,
                registry=resolved_registry,
                provider_table=table,
                transport=transport,
                timeout=timeout,
                probe=probe,
            )
            for name in names
        ),
        return_exceptions=True,
    )
    rows: list[AccountHealth] = []
    for name, outcome in zip(names, results, strict=True):
        if isinstance(outcome, AccountHealth):
            rows.append(outcome)
            continue
        detail = (
            outcome.message
            if isinstance(outcome, CodeGuardianError)
            else f"{type(outcome).__name__}: {outcome}"
        )
        rows.append(
            AccountHealth(
                provider=name,
                status="unknown",
                detail=detail,
                capability=capability_for(name),
                balance=BalanceInfo(False, reason="probe did not complete"),
            )
        )
    return tuple(rows)
