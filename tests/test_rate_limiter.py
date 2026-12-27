"""Tests for the sliding-window rate limiter.

They run against fakeredis, an in-memory Redis that runs the real Lua script.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import fakeredis
import pytest
import redis.asyncio as redis_lib

from sentinel.core.rate_limiter import RateLimiter

pytestmark = pytest.mark.anyio


class TestRateLimiter:
    @pytest.fixture
    def limiter(self):
        return RateLimiter(fakeredis.FakeAsyncRedis(), max_requests=5, window_seconds=60)

    async def test_allows_up_to_the_limit_then_blocks(self, limiter):
        results = [await limiter.is_allowed("user-1") for _ in range(6)]
        assert results == [True] * 5 + [False]

    async def test_requests_at_the_same_moment_cannot_beat_the_limit(self, limiter):
        # Counting and adding used to be separate Redis calls, so all ten could
        # read "0 so far" before any of them was added.
        results = await asyncio.gather(*(limiter.is_allowed("user-1") for _ in range(10)))
        assert results.count(True) == 5

    async def test_same_timestamp_is_not_counted_as_one_request(self, limiter):
        with patch("sentinel.core.rate_limiter.time.time", return_value=1_000.0):
            results = [await limiter.is_allowed("user-1") for _ in range(6)]
        assert results == [True] * 5 + [False]

    async def test_window_slides(self, limiter):
        with patch("sentinel.core.rate_limiter.time.time") as now:
            now.return_value = 1_000.0
            for _ in range(3):
                assert await limiter.is_allowed("user-1")
            now.return_value = 1_030.0
            for _ in range(2):
                assert await limiter.is_allowed("user-1")
            assert not await limiter.is_allowed("user-1")
            # The first three are older than 60 seconds now, the other two are not.
            now.return_value = 1_061.0
            results = [await limiter.is_allowed("user-1") for _ in range(4)]
        assert results == [True] * 3 + [False]

    async def test_each_client_has_its_own_limit(self, limiter):
        for _ in range(5):
            await limiter.is_allowed("user-1")
        assert not await limiter.is_allowed("user-1")
        assert await limiter.is_allowed("user-2")

    async def test_a_quiet_client_is_forgotten(self, limiter):
        # The key expires with the window, so Redis does not fill up with old clients.
        await limiter.is_allowed("user-1")
        assert 0 < await limiter.client.ttl(limiter._build_key("user-1")) <= 60

    async def test_get_remaining_counts_down_to_zero(self, limiter):
        assert await limiter.get_remaining("user-1") == 5
        for _ in range(7):
            await limiter.is_allowed("user-1")
        assert await limiter.get_remaining("user-1") == 0


class TestRedisIsDown:
    @pytest.fixture
    def limiter(self):
        client = AsyncMock()
        client.eval.side_effect = redis_lib.RedisError("down")
        client.zcount.side_effect = redis_lib.RedisError("down")
        return RateLimiter(client, max_requests=10, window_seconds=60)

    async def test_requests_are_let_through(self, limiter):
        assert await limiter.is_allowed("user-1") is True

    async def test_remaining_reports_the_full_limit(self, limiter):
        assert await limiter.get_remaining("user-1") == 10
