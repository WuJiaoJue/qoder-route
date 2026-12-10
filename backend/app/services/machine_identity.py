"""Per-account machine identity for Qoder-bound requests.

Why this module exists
----------------------
The native qodercli signs inference requests with the embedded WASM auth module
(`qoder_auth_wasm.wasm`), but that module can only fill the machine-fingerprint
headers with placeholders derived from the machineId string it is handed
(measured on this backend's signer: `Cosy-MachineToken` = the raw machineId
UUID, `Cosy-MachineType` = "5", the client type). The native client knows this
and compensates: its request preparation (`Dh` in the shipped bundle) *strips*
both headers from the signed output and re-adds them from the device fingerprint
cache (`~/.qoder/umid-cache.json`, values issued by Qoder's per-account umid
service):

    headers = signedHeaders()
    for key in headers:
        if key.lower() in ("cosy-machinetoken", "cosy-machinetype"):
            del headers[key]
    headers.update(machineInfoHeaders())   # token/type from the umid cache

The umid cache is refreshed per account (native re-fetches on account change),
so a per-account identity is the native shape — not a deviation.

This backend serves a pool of accounts from one host. Wiring up native umid
issuance means extracting and running Qoder's embedded fingerprint binary per
account; until that exists, we generate per-account identities in the native
*format* so pool traffic carries no obviously synthetic markers (a UUID in the
88-char token slot, "5" in the 18-hex type slot) — the same class of signal the
harness-opener gating already demonstrated upstream reads. Values are stable per
account (persisted in the accounts table, backfilled at startup), never shared
across accounts, and derived only from `secrets`.

Format reference (measured from a real umid-cache.json, 2026-12):
    machineToken: 88 chars, base64url alphabet (A-Za-z0-9-_)
    machineType:  18 chars, lowercase hex
    machineCode:  18 chars, lowercase hex
    machineId:    UUID (native uses the installation id here)
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import socket
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("qoderroute.machine_identity")

# Observed lengths from a real umid-cache.json (see module docstring).
TOKEN_CHARS = 88   # base64url of 66 bytes: secrets.token_urlsafe(66) -> 88 chars
TYPE_LEN = 18      # lowercase hex
CODE_LEN = 18      # lowercase hex


@dataclass(frozen=True)
class MachineIdentity:
    machine_id: str
    machine_token: str
    machine_type: str
    machine_code: str


def new_machine_id() -> str:
    import uuid

    return str(uuid.uuid4())


def new_token() -> str:
    """88-char base64url string, same alphabet/length as native machineToken."""
    return secrets.token_urlsafe(66)[:TOKEN_CHARS]


def _hex_str(length: int) -> str:
    # token_hex gives 2 chars per byte; trim to the exact native length.
    return secrets.token_hex((length + 1) // 2)[:length]


def new_type() -> str:
    return _hex_str(TYPE_LEN)


def new_code() -> str:
    return _hex_str(CODE_LEN)


def generate_fields() -> dict[str, str]:
    """Full identity field set for a newly created account row."""
    return {
        "machine_id": new_machine_id(),
        "machine_token": new_token(),
        "machine_type": new_type(),
        "machine_code": new_code(),
    }


_HOSTNAME_STRIP = re.compile(r"[^\x21-\x7e]+")


def hostname() -> str:
    """Header-safe hostname, mirroring the native normalization.

    Native keeps printable ASCII, replaces anything else with dashes, collapses
    runs, and truncates long values with a sha256 suffix so the header stays
    bounded. Only used on openapi-style calls (native sends it there, not on
    /infer).
    """
    raw = socket.gethostname() or "unknown"
    safe = _HOSTNAME_STRIP.sub("-", raw).strip("-")
    safe = re.sub(r"-{2,}", "-", safe)
    if len(safe) > 96:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        safe = safe[:88].rstrip("-") + "-" + digest
    return safe or f"unknown-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def from_fields(
    machine_id: Optional[str],
    machine_token: Optional[str],
    machine_type: Optional[str],
    machine_code: Optional[str] = None,
    account_id: object = "?",
) -> MachineIdentity:
    """Build an identity from raw field values, filling gaps in memory.

    Startup backfill (core/database.py) guarantees persisted values for every
    row; the ephemeral fill here is only a safety net so a request never sends
    the WASM placeholders even if a row was created out-of-band.
    """
    mid = (machine_id or "").strip() or new_machine_id()
    token = (machine_token or "").strip() or new_token()
    mtype = (machine_type or "").strip() or new_type()
    code = (machine_code or "").strip() or new_code()
    missing = [
        name
        for name, value in (
            ("machine_id", machine_id),
            ("machine_token", machine_token),
            ("machine_type", machine_type),
            ("machine_code", machine_code),
        )
        if not (value or "").strip()
    ]
    if missing:
        logger.warning(
            "account %s missing %s; using ephemeral identity (restart backfills)",
            account_id, ",".join(missing),
        )
    return MachineIdentity(mid, token, mtype, code)


def from_account(account) -> MachineIdentity:
    """Build an identity from an Account ORM row (see from_fields)."""
    return from_fields(
        getattr(account, "machine_id", None),
        getattr(account, "machine_token", None),
        getattr(account, "machine_type", None),
        getattr(account, "machine_code", None),
        account_id=getattr(account, "id", "?"),
    )


def infer_replacements(identity: MachineIdentity) -> dict[str, str]:
    """Headers to set after stripping the WASM placeholders (native `pa()` shape).

    Native omits both when the umid cache has no token; we always have values,
    so both are always present.
    """
    return {
        "Cosy-MachineToken": identity.machine_token,
        "Cosy-MachineType": identity.machine_type,
    }


WASM_PLACEHOLDER_HEADERS = ("cosy-machinetoken", "cosy-machinetype")


def strip_wasm_placeholders(headers: dict) -> int:
    """Remove the WASM-filled machine fingerprint headers, any casing.

    Returns the number of headers removed (native `Dh` deletes before
    re-adding the real values).
    """
    removed = 0
    for key in list(headers):
        if key.lower() in WASM_PLACEHOLDER_HEADERS:
            del headers[key]
            removed += 1
    return removed


# --- openapi-side headers (jobToken exchange, userinfo, plan, quota) ---------

_identity_cache: dict[str, MachineIdentity] = {}


async def for_pat(pat: str) -> Optional[MachineIdentity]:
    """Resolve the persisted identity for a pool account by PAT (cached).

    Returns None when the PAT is not a pool account; callers then fall back to
    the plain header set (the pre-existing behavior).
    """
    cached = _identity_cache.get(pat)
    if cached is not None:
        return cached
    try:
        from sqlalchemy import select

        from app.core.database import async_session
        from app.models.account import Account

        async with async_session() as session:
            row = (
                await session.execute(
                    select(Account).where(Account.pat_token == pat)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            identity = from_account(row)
    except Exception:
        logger.exception("machine identity lookup failed for pat")
        return None
    _identity_cache[pat] = identity
    return identity


def openapi_headers(identity: MachineIdentity) -> dict[str, str]:
    """The full Cosy-Machine* set native attaches to openapi calls.

    Native's request pipeline sends MachineId/Code/Token/Type/Hostname (plus
    MachineOS/ClientType from the common header block) on openapi endpoints;
    this backend's quota/plan/exchange calls previously sent none of them.
    """
    return {
        "Cosy-MachineId": identity.machine_id,
        "Cosy-MachineCode": identity.machine_code,
        "Cosy-MachineToken": identity.machine_token,
        "Cosy-MachineType": identity.machine_type,
        "Cosy-MachineHostname": hostname(),
        "Cosy-MachineOS": "x86_64_linux",
    }