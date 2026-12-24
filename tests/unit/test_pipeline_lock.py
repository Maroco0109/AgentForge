"""The per-user lock: only its owner renews or releases it."""

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from backend.gateway import cost_tracker
from backend.gateway.cost_tracker import RELEASE, RENEW, acquire_pipeline_lock
from backend.gateway.routes import pipeline


class FakeRedis:
    """Just enough of Redis, with the two scripts done in Python."""

    def __init__(self):
        self.data, self.renewed, self.broken = {}, 0, False

    async def set(self, key, value, nx, ex):
        if self.broken:
            raise ConnectionError
        assert nx and ex == cost_tracker.LOCK_SECONDS
        if key in self.data:
            return None
        self.data[key] = value
        return True

    async def eval(self, script, count, key, token, *rest):
        if self.broken:
            raise ConnectionError
        assert count == 1 and script in (RENEW, RELEASE)
        if self.data.get(key) != token:
            return 0
        if script == RENEW:
            self.renewed += 1
        else:
            del self.data[key]
        return 1


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cost_tracker, "get_redis", lambda: fake)
    return fake


async def test_a_second_holder_waits_until_the_owner_releases(redis):
    first = await acquire_pipeline_lock("u")
    assert first and await acquire_pipeline_lock("u") is None
    other = await acquire_pipeline_lock("someone else")
    assert other
    await first.release()
    again = await acquire_pipeline_lock("u")
    assert again
    await again.release()
    await other.release()
    assert redis.data == {}


async def test_a_late_release_does_not_free_the_lock_of_the_next_owner(redis):
    late = await acquire_pipeline_lock("u")
    redis.data.clear()  # it expired
    owner = await acquire_pipeline_lock("u")
    await late.release()
    assert redis.data == {owner.key: owner.token}
    await owner.release()


async def test_the_lock_is_renewed_while_it_is_held_and_not_after(redis, monkeypatch):
    lock = await acquire_pipeline_lock("u")
    lock._renewing.cancel()
    monkeypatch.setattr(cost_tracker, "LOCK_SECONDS", 0.03)
    lock.keep()
    await asyncio.sleep(0.1)
    assert redis.renewed >= 2 and not lock.lost
    redis.broken = True  # a short outage is not a lost lock
    await asyncio.sleep(0.03)
    redis.broken = False
    await asyncio.sleep(0.03)
    assert not lock.lost
    await lock.release()
    seen = redis.renewed
    await asyncio.sleep(0.05)
    assert redis.renewed == seen


async def test_a_lock_that_passed_to_someone_else_is_noticed(redis, monkeypatch):
    lock = await acquire_pipeline_lock("u")
    lock._renewing.cancel()
    monkeypatch.setattr(cost_tracker, "LOCK_SECONDS", 0.03)
    redis.data[lock.key] = "someone else"
    lock.keep()
    await asyncio.sleep(0.05)
    assert lock.lost
    await lock.release()
    assert redis.data[lock.key] == "someone else"


async def test_work_goes_on_without_redis(redis, monkeypatch):
    redis.broken = True
    lock = await acquire_pipeline_lock("u")
    assert lock and not lock.lost
    await lock.release()
    monkeypatch.setattr(cost_tracker, "get_redis", lambda: None)
    lock = await acquire_pipeline_lock("u")
    assert lock
    await lock.release()


async def test_a_lock_that_was_set_although_the_answer_got_lost_is_released(redis, monkeypatch):
    held = redis.set

    async def lose_the_answer(*args, **kwargs):
        await held(*args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(redis, "set", lose_the_answer)
    lock = await acquire_pipeline_lock("u")
    assert lock and redis.data
    await lock.release()
    assert redis.data == {}
    redis.data[lock.key] = "someone else"
    lock = await acquire_pipeline_lock("u")
    await lock.release()
    assert redis.data[lock.key] == "someone else"


async def test_a_cancelled_pipeline_frees_the_lock(redis, monkeypatch):
    async def allowed(*args):
        return True, 0, 1

    async def hang(*args):
        await asyncio.sleep(60)

    monkeypatch.setattr(pipeline, "check_budget", allowed)
    monkeypatch.setattr(pipeline, "get_user_router", hang)
    user = SimpleNamespace(id=uuid.uuid4(), role="free")
    task = asyncio.create_task(pipeline._execute_pipeline_core(SimpleNamespace(name="d"), user))
    await asyncio.sleep(0.1)
    assert redis.data
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert redis.data == {}
