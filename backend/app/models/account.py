import uuid

from sqlalchemy import Column, Integer, String, Boolean, DateTime, Float, Text
from sqlalchemy.sql import func
from app.core.database import Base


class Account(Base):
    __tablename__ = "accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False)
    pat_token = Column(Text, nullable=False, unique=True)
    pat_short = Column(String(32), nullable=False)

    # Unique machine identity per account (UUID for anti-fraud).
    # Nullable for backwards compat; backfilled at startup for legacy rows.
    machine_id = Column(String(36), nullable=True, default=lambda: str(uuid.uuid4()))

    # Device-fingerprint fields mirroring the native umid-cache.json shape
    # (88-char base64url token, 18-hex type/code). The WASM signer fills the
    # Cosy-MachineToken/Type headers with placeholders; direct_client strips
    # them and re-adds these values, exactly like the native client does with
    # its umid cache. Nullable; backfilled at startup (core/database.py).
    machine_token = Column(String(128), nullable=True)
    machine_type = Column(String(32), nullable=True)
    machine_code = Column(String(32), nullable=True)

    # Always true — per-account disable was removed; kept for pool filters / legacy rows.
    is_active = Column(Boolean, default=True, nullable=False)
    is_available = Column(Boolean, default=True, nullable=False)

    # Operator switch: False takes the account out of rotation until re-enabled.
    # Distinct from `is_active` (force-reset to 1 at every boot) and from
    # `is_available` (a derived flag rewritten by six different code paths).
    # Every `is_available` writer must AND with this, and routing must gate on
    # it directly. Disabling never clears quota/cooldown state, so re-enabling
    # restores the account exactly as it was.
    enabled = Column(Boolean, default=True, nullable=False, server_default="1")

    priority = Column(Integer, default=0, nullable=False)

    # Per-account "credits to keep in hand". A PAID model stops using this
    # account once its remaining quota would fall to this value, so the tail of
    # the allowance is never drained (0 = no reserve, the default).
    # Per-account rather than global because plans differ: a 3,000-credit plan
    # and a free-tier row cannot share one number. Free models and free-tier
    # accounts are never gated — see AccountPool._below_reserve.
    reserve_credits = Column(Integer, default=0, nullable=False, server_default="0")

    model_level = Column(String(64), default="auto", nullable=False)
    default_model = Column(String(64), default="", nullable=False)

    last_used_at = Column(DateTime(timezone=True), nullable=True)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    last_error_message = Column(String(512), nullable=True)
    consecutive_failures = Column(Integer, default=0, nullable=False)
    cooldown_until = Column(DateTime(timezone=True), nullable=True)

    total_requests = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)

    plan_tier = Column(String(64), nullable=True)
    plan_name = Column(String(64), nullable=True)
    is_paid = Column(Boolean, default=False, nullable=False)
    plan_end_date = Column(Float, nullable=True)

    email = Column(String(128), nullable=True)

    quota_total = Column(Float, nullable=True)
    quota_used = Column(Float, nullable=True)
    quota_remaining = Column(Float, nullable=True)
    quota_percentage = Column(Float, nullable=True)
    quota_unit = Column(String(16), default="credits", nullable=False)
    is_quota_exceeded = Column(Boolean, default=False, nullable=False)
    quota_expires_at = Column(Float, nullable=True)
    quota_fetched_at = Column(Float, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
