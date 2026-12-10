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

    # Credits the plan's own quota does not cover, reported separately because
    # upstream spends them in a different order:
    #
    #   dedicated_resource_remaining  campaign-granted "exclusive" credits
    #                                 (e.g. "Qoder Bot 专属积分" — a qbot package).
    #                                 Spent before the plan quota when the
    #                                 matching surface is used, and it expires on
    #                                 its own date, so it is not interchangeable
    #                                 with the plan balance.
    #   org_resource_remaining        the organisation's shared pool. Spent
    #                                 when the personal plan quota is exhausted.
    #
    # Both are NULL when upstream did not report them, which is different from
    # 0: an account on a plan without packages reports 0 from some endpoints and
    # omits the field from others, and only the omission is meaningful.
    dedicated_resource_remaining = Column(Float, nullable=True)
    dedicated_resource_total = Column(Float, nullable=True)
    dedicated_resource_name = Column(String(128), nullable=True)
    dedicated_resource_expires_at = Column(Float, nullable=True)
    org_resource_remaining = Column(Float, nullable=True)
    org_resource_cap = Column(Float, nullable=True)
    # The organisation the shared pool belongs to. Needed to count that pool
    # once instead of once per member: every account in an org reports the same
    # 500/500, so summing per account would multiply it by the member count.
    # Purchased top-up credits. Upstream's own "exhausted" check adds this to
    # the plan quota and the org pool (qodercli's IMe), so it is spendable on
    # the same surfaces as the plan quota.
    add_on_remaining = Column(Float, nullable=True)
    add_on_total = Column(Float, nullable=True)
    org_id = Column(String(64), nullable=True)
    org_name = Column(String(128), nullable=True)

    @property
    def spendable_total(self):
        """Credits upstream will draw on, summed the way its own CLI sums them.

        qodercli decides "exhausted" with
        ``userQuota.remaining + addOnQuota.remaining + orgResourcePackage.remaining``
        (its ``IMe``/``Hut`` pair), so these three pools are interchangeable to
        that check and adding them is correct for "is this account empty".

        ``dedicated_resource_remaining`` is deliberately excluded: it is a
        per-surface campaign grant ("Qoder Bot 专属积分" covers Qoder Bot runs,
        not a qfmodel chat), so counting it here would claim spendable credits
        that a chat cannot reach. It gets its own routing allowance instead.

        Returns None when no balance is known at all, so a caller can tell
        "not reported" from "reported zero".
        """
        parts = [self.quota_remaining, self.add_on_remaining, self.org_resource_remaining]
        known = [p for p in parts if isinstance(p, (int, float))]
        if not known:
            return None
        return float(sum(known))

    @property
    def available_credits(self):
        """Display total across every pool. Not a routing input."""
        spendable = self.spendable_total
        dedicated = self.dedicated_resource_remaining
        if spendable is None and not isinstance(dedicated, (int, float)):
            return None
        return float((spendable or 0.0) + (dedicated if isinstance(dedicated, (int, float)) else 0.0))

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
