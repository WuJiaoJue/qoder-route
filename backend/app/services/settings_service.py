"""DB-backed runtime settings with an in-memory cache.

Reads are synchronous dict lookups, so hot paths (e.g. the worker log
reader checking a flag per line) never touch the database.
"""
import logging
from typing import Optional

from sqlalchemy import select

from app.core.database import async_session
from app.models.app_setting import AppSetting

logger = logging.getLogger("qoderroute.settings")

SettingValue = bool | str | int | list[str]

_QODER_INFER_BASES = frozenset({"api1", "api2", "api3"})

# How the pool picks the next PAT. Ordering is applied in Python (not SQL)
# because `spread` depends on live in-flight counts, which only exist in memory.
#   fill_first — highest priority, then lowest id. Default: sticks to one PAT so
#                a near-empty account's remaining credit is not scattered.
#   spread     — fewest in-flight requests first, then most remaining credit.
#                Useful for bursts / parallel agents: no single PAT gets stacked.
#   least_used — fewest lifetime requests first, then lowest id. Evens out wear.
#   by_conversation — deterministic shard: one conversation always starts on the
#                same account, different conversations land on different
#                accounts. Distributes concurrency across the pool without
#                breaking conversation locality; degrades to fill_first when the
#                client sends no session identifier.
ROUTING_STRATEGIES = frozenset({"fill_first", "spread", "least_used", "by_conversation"})

_DEFAULTS: dict[str, SettingValue] = {
    "worker_logs_enabled": True,
    "worker_retry_allow": False,
    "worker_proxy_use": False,
    "accounts_show_email": True,
    "accounts_show_tokens": True,
    "accounts_show_requests": True,
    "accounts_auto_delete_exhausted": False,
    "qoder_infer_base": "api3",
    "routing_strategy": "fill_first",
    # Keep successive turns of one conversation on the same pooled account.
    # A preference only: an expired pin or an unroutable account falls through
    # to the normal strategy. (Not for cache warmth — measured, the upstream
    # cache is not account-sharded; see docs/conversation-sharding.md.)
    "conversation_affinity": True,
    # How long terminal request summaries stay in SQLite. This is what bounds
    # the traffic chart: a window longer than the retention just shows less
    # data. 0 = keep forever (unbounded growth, ~120 bytes per row).
    "request_retention_days": 30,
    # Desktop Cosy version the campaigns (check-in) endpoint expects. This is a
    # different product line from the CLI version tracked by qoder_version.py,
    # so it cannot be derived — but it must stay adjustable, because a stale
    # value makes the campaign list come back empty and that is indistinguishable
    # from "nothing is offered today".
    "campaign_cosy_version": "0.4.8",
    "campaign_probe_enabled": True,
    # Upstream rejects DSH's literal agent fingerprint (see
    # direct_client._disguise_as_qoder_cli). Off switches the workaround
    # back to byte-exact passthrough, for when upstream stops matching on it.
    "normalize_agent_fingerprint": True,
    # The two confirmed shapes are matched against the whole request, not only
    # the leading system message, so conversation history that quotes a harness
    # identity sentence is neutralized too. Off restores byte-exact history.
    "normalize_message_identity": True,
    # The caller's own words are the one field a rewrite could change the
    # meaning of, so it stays verbatim unless explicitly requested.
    "neutralize_user_content": False,
    # Source of the machine-fingerprint values sent upstream (see
    # services/machine_identity.py). "generated" = per-account values in
    # native format (default; proven against upstream). "device" = the real
    # device-level umid triple from ~/.qoder/umid-cache.json, shared across
    # accounts exactly as native Linux behaves on one machine; falls back to
    # the stored generated values when cache and binary are unavailable.
    # Switching needs a service restart to clear the per-PAT identity cache.
    "machine_identity_source": "generated",
}

# Bounds for integer settings. `request_retention_days` allows 0 (unlimited) and
# caps at a decade, so a mistyped 999999 cannot silently ask for absurd data.
_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "request_retention_days": (0, 3650),
}

_cache: dict[str, SettingValue] = {
    key: list(value) if isinstance(value, list) else value
    for key, value in _DEFAULTS.items()
}


def _normalize_value(key: str, value: object) -> Optional[SettingValue]:
    """Validate a setting supplied by the API or read from storage."""
    default = _DEFAULTS.get(key)
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if value == "true":
            return True
        if value == "false":
            return False
        return None
    if isinstance(default, int) and not isinstance(default, bool):
        # Values round-trip through the key/value table as strings, so accept
        # both an int (from the API) and a numeric string (from storage).
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = int(value.strip())
            except ValueError:
                return None
        else:
            return None
        bounds = _INT_BOUNDS.get(key)
        if bounds and not (bounds[0] <= parsed <= bounds[1]):
            return None
        return parsed
    if key == "qoder_infer_base" and isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in _QODER_INFER_BASES:
            return candidate
    if key == "routing_strategy" and isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in ROUTING_STRATEGIES:
            return candidate
    # Plain string settings. Without an explicit branch here every other
    # string key falls through to `return None` and the API update is
    # silently dropped (campaign_cosy_version was affected until 2026-12-10).
    if key == "campaign_cosy_version" and isinstance(value, str):
        candidate = value.strip()
        if 3 <= len(candidate) <= 32:  # mirrors the API schema bounds
            return candidate
    if key == "machine_identity_source" and isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in ("generated", "device"):
            return candidate
    return None


def _serialize_value(value: SettingValue) -> str:
    if isinstance(value, list):
        import json
        return json.dumps(value, separators=(",", ":"))
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


async def load() -> None:
    """Pull persisted values into the cache. Called once at startup."""
    async with async_session() as session:
        rows = (await session.execute(select(AppSetting))).scalars().all()
    loaded = {
        key: list(value) if isinstance(value, list) else value
        for key, value in _DEFAULTS.items()
    }
    for row in rows:
        normalized = _normalize_value(row.key, row.value)
        if normalized is not None:
            loaded[row.key] = normalized
    _cache.clear()
    _cache.update(loaded)
    logger.info(f"Settings loaded: {_cache}")


def get(key: str) -> SettingValue:
    return _cache.get(key, _DEFAULTS.get(key, False))


def get_qoder_infer_base() -> str:
    value = _cache.get("qoder_infer_base", _DEFAULTS["qoder_infer_base"])
    normalized = _normalize_value("qoder_infer_base", value)
    return str(normalized or _DEFAULTS["qoder_infer_base"])


def snapshot() -> dict[str, SettingValue]:
    return {
        key: list(value) if isinstance(value := _cache.get(key, default), list) else value
        for key, default in _DEFAULTS.items()
    }


async def update(values: dict[str, SettingValue]) -> dict[str, SettingValue]:
    """Persist known keys and refresh the cache. Unknown keys are ignored."""
    normalized_values: dict[str, SettingValue] = {}
    for key, value in values.items():
        normalized = _normalize_value(key, value)
        if normalized is not None:
            normalized_values[key] = normalized

    async with async_session() as session:
        for key, value in normalized_values.items():
            row = await session.get(AppSetting, key)
            if row is None:
                session.add(AppSetting(key=key, value=_serialize_value(value)))
            else:
                row.value = _serialize_value(value)
        await session.commit()
    _cache.update(normalized_values)
    return snapshot()
