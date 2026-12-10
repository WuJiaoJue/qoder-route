from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from app.core.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    connect_args={"check_same_thread": False, "timeout": 30},
)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_on_connect(dbapi_conn, _connection_record):
    """WAL + busy_timeout so concurrent mark_success / routing writes don't stall."""
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with async_session() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db():
    from app.models.account import Account  # noqa
    from app.models.pool_counter import PoolCounter  # noqa
    from app.models.app_setting import AppSetting  # noqa
    from app.models.request_summary import RequestSummary  # noqa
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Drop retired campaign columns BEFORE the account migration: legacy
        # DBs carry campaign-era machine_token/machine_type columns, and the
        # migration now owns those names for native-format fingerprints.
        await _drop_legacy_activity_state(conn)
        await _migrate_account_quota_columns(conn)
        await _ensure_pat_unique_index(conn)
        await _drop_retired_panel_auth(conn)
        await _reactivate_all_accounts(conn)


async def _migrate_account_quota_columns(conn):
    """Add plan/quota columns to existing accounts table (idempotent)."""
    from sqlalchemy import text
    new_columns = {
        "plan_tier": "VARCHAR(64)",
        "plan_name": "VARCHAR(64)",
        "is_paid": "BOOLEAN DEFAULT 0",
        "plan_end_date": "FLOAT",
        "email": "VARCHAR(128)",
        "quota_total": "FLOAT",
        "quota_used": "FLOAT",
        "quota_remaining": "FLOAT",
        "quota_percentage": "FLOAT",
        "quota_unit": "VARCHAR(16) DEFAULT 'credits'",
        "is_quota_exceeded": "BOOLEAN DEFAULT 0",
        "quota_expires_at": "FLOAT",
        "quota_fetched_at": "FLOAT",
        "machine_id": "VARCHAR(36)",
        # Native-format device fingerprint fields (see services/machine_identity.py).
        "machine_token": "VARCHAR(128)",
        "machine_type": "VARCHAR(32)",
        "machine_code": "VARCHAR(32)",
        # Operator enable/disable switch. Defaults to 1 so every pre-existing
        # row keeps routing exactly as before the upgrade.
        "enabled": "BOOLEAN DEFAULT 1",
        # Per-account credit reserve (0 = no reserve). Defaults to 0 so existing
        # rows keep routing exactly as before.
        "reserve_credits": "INTEGER DEFAULT 0",
        # Report-only extra balances. NULL means "upstream did not say", which
        # is not the same as 0, so these are added without a DEFAULT.
        "dedicated_resource_remaining": "FLOAT",
        "dedicated_resource_total": "FLOAT",
        "dedicated_resource_name": "VARCHAR(128)",
        "dedicated_resource_expires_at": "FLOAT",
        "org_resource_remaining": "FLOAT",
        "org_resource_cap": "FLOAT",
        "add_on_remaining": "FLOAT",
        "add_on_total": "FLOAT",
        "org_id": "VARCHAR(64)",
        "org_name": "VARCHAR(128)",
    }
    result = await conn.execute(text("PRAGMA table_info(accounts)"))
    existing = {row[1] for row in result.fetchall()}
    for name, col_type in new_columns.items():
        if name not in existing:
            await conn.execute(text(f"ALTER TABLE accounts ADD COLUMN {name} {col_type}"))
    # SQLite stores a literal NULL for rows that predate a DEFAULTed column, so
    # normalise it: routing gates on `enabled == True`, and NULL would silently
    # drop every legacy account out of rotation.
    await conn.execute(text("UPDATE accounts SET enabled = 1 WHERE enabled IS NULL"))
    # Same NULL hazard for the reserve: a NULL would make the "> reserve"
    # comparison never true and silently drop the account from paid routing.
    await conn.execute(text("UPDATE accounts SET reserve_credits = 0 WHERE reserve_credits IS NULL"))
    # Backfill machine identity fields for accounts created before they existed.
    await _backfill_machine_identities(conn)


async def _backfill_machine_identities(conn):
    """Assign per-account machine identity fields to rows that lack them.

    Each account must present as a unique device to Qoder's anti-fraud, so a
    shared/empty machine_id is unacceptable. The fingerprint fields (token /
    type / code) mirror the native umid-cache format so pool traffic carries no
    obviously synthetic markers; see services/machine_identity.py.

    Shape-aware: legacy DBs may carry campaign-era machine_token/machine_type
    values in the old shape. Values that do not match the native format are
    regenerated, so re-running init_db is idempotent for valid rows and
    self-heals stale ones."""
    import re

    from sqlalchemy import text

    from app.services.machine_identity import generate_fields

    token_re = re.compile(r"[A-Za-z0-9_-]{88}")
    hex18_re = re.compile(r"[0-9a-f]{18}")

    result = await conn.execute(text(
        "SELECT id, machine_id, machine_token, machine_type, machine_code "
        "FROM accounts"))
    rows = result.fetchall()
    for account_id, machine_id, machine_token, machine_type, machine_code in rows:
        if (machine_id and len(machine_id) == 36
                and machine_token and token_re.fullmatch(machine_token)
                and machine_type and hex18_re.fullmatch(machine_type)
                and machine_code and hex18_re.fullmatch(machine_code)):
            continue
        fields = generate_fields()
        # Keep an existing well-formed machine_id: it may already be in
        # upstream rotation. Regenerate only the malformed/missing fields.
        if machine_id and len(machine_id) == 36:
            fields["machine_id"] = machine_id
        await conn.execute(text(
            "UPDATE accounts SET machine_id = :mid, machine_token = :mtok, "
            "machine_type = :mtype, machine_code = :mcode WHERE id = :aid"),
            {"mid": fields["machine_id"], "mtok": fields["machine_token"],
             "mtype": fields["machine_type"], "mcode": fields["machine_code"],
             "aid": account_id})


async def _reactivate_all_accounts(conn):
    """Account disable was removed — wake any rows left inactive in the DB."""
    from sqlalchemy import text

    await conn.execute(text("UPDATE accounts SET is_active = 1 WHERE is_active = 0"))


async def _drop_legacy_activity_state(conn):
    """Remove the retired Qoder campaign identity/counter storage.

    `machine_token` / `machine_type` are deliberately NOT dropped: they were
    campaign-era columns once, but they are now the native-format fingerprint
    columns (see services/machine_identity.py). On legacy DBs the migration
    keeps whatever campaign values sit there — real umid values are better
    than generated ones — and the backfill fills any row still missing fields.
    """
    from sqlalchemy import text

    legacy_columns = (
        "activity_id",
        "activity_status",
        "activity_label",
        "activity_model",
        "activity_limit",
        "activity_used",
        "activity_remaining",
        "activity_expires_at",
        "activity_checked_at",
        "activity_claimed_at",
    )
    result = await conn.execute(text("PRAGMA table_info(accounts)"))
    existing = {row[1] for row in result.fetchall()}
    for name in legacy_columns:
        if name in existing:
            await conn.execute(text(f'ALTER TABLE accounts DROP COLUMN "{name}"'))

    await conn.execute(text(
        "DELETE FROM app_settings "
        "WHERE key IN ('accounts_auto_delete_keep_activity', "
        "'account_activity_checks_enabled')"
    ))


async def _drop_retired_panel_auth(conn):
    """Panel API-key gate and model probes were removed."""
    from sqlalchemy import text

    await conn.execute(text("DROP TABLE IF EXISTS api_keys"))
    await conn.execute(text(
        "DELETE FROM app_settings "
        "WHERE key IN ('auth_enabled', 'probe_interval_minutes', 'probe_model_keys')"
    ))


async def _ensure_pat_unique_index(conn):
    """Unique PAT so the same token cannot enter the pool twice.

    create_all will not add the index to an existing table; do it here.
    Duplicate rows leftover from before this constraint are left as-is —
    the index create fails and we log rather than wiping accounts.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError, OperationalError

    try:
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_accounts_pat_token "
            "ON accounts (pat_token)"
        ))
    except (OperationalError, IntegrityError):
        import logging
        logging.getLogger("qoderroute.db").warning(
            "Could not create unique PAT index — duplicate tokens already exist"
        )

