"""AI quota enforcement — daily counters (via the atomic `increment_ai_usage`
SQL function) plus windowed "once per N days" checks for program/physique.

The quota day (and reset) follows Gemini's free-tier boundary: midnight Pacific.
"""

import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings
from app.db import create_db_engine

PACIFIC = ZoneInfo("America/Los_Angeles")
logger = logging.getLogger("vulcan.quotas")

# Sentinel for a disabled quota: high enough that no real usage reaches it.
UNLIMITED = 2_147_483_647


def increment_usage(user_id: str, feature: str, limit: int) -> bool:
    """Increment the user's daily counter for `feature`. False → quota exhausted."""
    if not settings.quota_enabled:
        limit = UNLIMITED
    engine = create_db_engine()
    with engine.begin() as conn:
        allowed = conn.execute(
            text("select public.increment_ai_usage(cast(:user_id as uuid), :feature, :limit)"),
            {"user_id": user_id, "feature": feature, "limit": limit},
        ).scalar()
    return bool(allowed)


def release_usage(user_id: str, feature: str, usage_day: date) -> None:
    """Give back one daily use after a failed call, so a failure never costs a turn.

    `usage_day` is the Pacific date captured before `increment_usage`, so a call that
    straddles midnight refunds the day it was charged to. Never goes below zero.
    Best-effort: a refund failure is logged and must not mask the original error.
    """
    try:
        engine = create_db_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    update public.ai_usage
                    set count = greatest(count - 1, 0), updated_at = now()
                    where user_id = cast(:u as uuid) and feature = :f and usage_date = :d
                    """
                ),
                {"u": user_id, "f": feature, "d": usage_day},
            )
    except Exception:  # noqa: BLE001
        logger.warning("quota refund failed for %s/%s", user_id, feature, exc_info=True)


def quota_resets_at(now: datetime | None = None) -> str:
    """ISO (UTC) timestamp of the next midnight Pacific — when quotas reset."""
    current = (now or datetime.now(timezone.utc)).astimezone(PACIFIC)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).isoformat()


def pacific_today() -> date:
    return datetime.now(PACIFIC).date()


def reserve_once_per_days(
    user_id: str, feature: str, days: int, usage_day: date
) -> tuple[bool, date | None]:
    """Atomically claim the one use allowed per `days`. Returns (allowed, last_used_date).

    The advisory lock serialises requests for the same user + feature, so parallel
    calls can't all pass the check. Give the use back with `release_usage` on failure.
    """
    engine = create_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{user_id}:{feature}"},
        )
        last = conn.execute(
            text(
                """
                select max(usage_date) from public.ai_usage
                where user_id = cast(:u as uuid) and feature = :f and count > 0
                """
            ),
            {"u": user_id, "f": feature},
        ).scalar()
        if settings.quota_enabled and last is not None and (usage_day - last).days < days:
            return False, last
        conn.execute(
            text(
                """
                insert into public.ai_usage (user_id, usage_date, feature, count)
                values (cast(:u as uuid), :d, :f, 1)
                on conflict (user_id, usage_date, feature)
                do update set count = ai_usage.count + 1, updated_at = now()
                """
            ),
            {"u": user_id, "f": feature, "d": usage_day},
        )
    return True, last


def register_attempt(user_id: str, feature: str, limit: int) -> bool:
    """Count an attempt that is never refunded. False → too many attempts today."""
    engine = create_db_engine()
    with engine.begin() as conn:
        allowed = conn.execute(
            text("select public.increment_ai_usage(cast(:u as uuid), :f, :limit)"),
            {"u": user_id, "f": f"{feature}_attempt", "limit": limit},
        ).scalar()
    return bool(allowed)


def claim_global_request() -> bool:
    """Count one Gemini request against the app-wide daily cap. False → cap reached."""
    engine = create_db_engine()
    with engine.begin() as conn:
        count = conn.execute(
            text(
                """
                insert into public.ai_global_usage (usage_date, count) values (:d, 1)
                on conflict (usage_date) do update set count = ai_global_usage.count + 1
                where ai_global_usage.count < :cap
                returning count
                """
            ),
            {"d": pacific_today(), "cap": settings.gemini_daily_request_cap},
        ).scalar()
    return count is not None


def window_resets_at(last_used: date, days: int) -> str:
    """ISO (UTC) timestamp when a `days`-window that started on `last_used` resets."""
    reset = datetime.combine(last_used + timedelta(days=days), time(0, 0), tzinfo=PACIFIC)
    return reset.astimezone(timezone.utc).isoformat()
