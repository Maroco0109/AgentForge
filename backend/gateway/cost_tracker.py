"""Redis-based daily LLM cost tracking with circuit breaker."""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from backend.gateway.rate_limiter import get_redis
from backend.gateway.rbac import get_permission, is_unlimited
from backend.shared.database import AsyncSessionLocal
from backend.shared.models import UserDailyCost, UserRole

logger = logging.getLogger(__name__)


def _today_key(user_id: str) -> str:
    """Build Redis key for today's cost budget."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"cost_budget:{user_id}:{today}"


async def get_daily_cost(user_id: str) -> float:
    """Get today's accumulated cost from Redis."""
    redis = get_redis()
    if redis is None:
        return 0.0
    try:
        value = await redis.get(_today_key(user_id))
        return float(value) if value else 0.0
    except Exception:
        logger.warning("Failed to get daily cost from Redis", exc_info=True)
        return 0.0


async def check_budget(user_id: str, role: UserRole) -> tuple[bool, float, float]:
    """Check if user is within daily cost budget.

    Returns:
        Tuple of (allowed, current_cost, limit).
    """
    limit = get_permission(role, "max_cost_per_day_usd")
    if is_unlimited(limit):
        current = await get_daily_cost(user_id)
        return True, current, -1

    current = await get_daily_cost(user_id)
    return current < limit, current, float(limit)


async def record_cost(user_id: str, cost: float) -> float:
    """Record LLM cost and return new accumulated total.

    Uses Redis INCRBYFLOAT with 48-hour TTL.
    Also persists to PostgreSQL for audit.
    """
    if cost <= 0:
        return await get_daily_cost(user_id)

    redis = get_redis()
    if redis is None:
        return 0.0  # Skip tracking when Redis unavailable

    try:
        key = _today_key(user_id)
        # Use pipeline for atomic incrbyfloat + expire
        pipe = redis.pipeline()
        pipe.incrbyfloat(key, cost)
        pipe.expire(key, 172800)  # 48 hours TTL
        results = await pipe.execute()
        new_total = float(results[0])
    except Exception:
        logger.warning("Failed to record cost in Redis", exc_info=True)
        return cost

    # Persist to DB asynchronously (best-effort)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await _persist_daily_cost(user_id, today, new_total)

    return new_total


LOCK_SECONDS = 300
# Compare and act in one step, so a lock that has passed to someone else is never touched.
RENEW = """
if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("expire", KEYS[1], ARGV[2]) end
return 0
"""
RELEASE = """
if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) end
return 0
"""


class PipelineLock:
    """The per-user lock while it is held. It renews itself and only its owner releases it."""

    def __init__(self, user_id: str, redis):
        self.key, self.token = f"pipeline_lock:{user_id}", uuid.uuid4().hex
        self.redis = redis
        self.lost = False
        self._renewing: asyncio.Task | None = None

    def keep(self) -> None:
        self._renewing = asyncio.create_task(self._renew())

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(LOCK_SECONDS / 3)
            try:
                if not await self.redis.eval(RENEW, 1, self.key, self.token, LOCK_SECONDS):
                    logger.warning("Pipeline lock was lost while it was in use")
                    self.lost = True
                    return
            except Exception:
                logger.warning("Failed to renew pipeline lock", exc_info=True)

    async def release(self) -> None:
        if self._renewing:
            self._renewing.cancel()
        if self.redis is None:
            return
        try:
            await self.redis.eval(RELEASE, 1, self.key, self.token)
        except Exception:
            logger.warning("Failed to release pipeline lock", exc_info=True)


async def acquire_pipeline_lock(user_id: str) -> PipelineLock | None:
    """Acquire per-user pipeline lock to prevent concurrent executions.

    Prevents TOCTOU race between check_budget() and record_cost(). Returns None when another
    execution holds it. The caller must release the returned lock.
    """
    redis = get_redis()
    if redis is None:
        return PipelineLock(user_id, None)  # Allow if Redis unavailable
    lock = PipelineLock(user_id, redis)
    try:
        if not await redis.set(lock.key, lock.token, nx=True, ex=LOCK_SECONDS):
            return None
    except Exception:
        logger.warning("Failed to acquire pipeline lock", exc_info=True)
        # Allow on error (graceful degradation). Redis may have set it although the answer got lost,
        # so the caller still releases it.
        return lock
    lock.keep()
    return lock


async def _persist_daily_cost(user_id: str, date: str, total: float) -> None:
    """Persist daily cost to PostgreSQL for audit."""
    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(UserDailyCost).where(
                    UserDailyCost.user_id == user_id,
                    UserDailyCost.date == date,
                )
            )
            record = result.scalar_one_or_none()
            if record:
                record.total_cost = total
            else:
                record = UserDailyCost(
                    user_id=user_id,
                    date=date,
                    total_cost=total,
                )
                session.add(record)
            await session.commit()
    except Exception:
        logger.warning("Failed to persist daily cost to DB", exc_info=True)
