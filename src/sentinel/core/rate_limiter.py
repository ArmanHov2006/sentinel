"""Sliding-window rate limiter backed by Redis sorted sets."""

import time
import uuid

import structlog

from sentinel.core.metrics import metrics

logger = structlog.get_logger()

# Redis runs a script as one step, so no other request can get in between the
# count and the add. Returns 1 if the request is allowed, 0 if not.
CHECK_AND_ADD = """
local key, now, window, limit, request_id = KEYS[1], ARGV[1], ARGV[2], ARGV[3], ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
if redis.call('ZCARD', key) >= tonumber(limit) then
    return 0
end
redis.call('ZADD', key, now, request_id)
redis.call('EXPIRE', key, window)
return 1
"""


class RateLimiter:
    def __init__(self, client, max_requests: int, window_seconds: int):
        self.client = client
        self.max_requests = max_requests
        self.window_seconds = window_seconds

    def _build_key(self, identifier: str) -> str:
        return f"rate:{identifier}"

    async def is_allowed(self, identifier: str) -> bool:
        try:
            allowed = await self.client.eval(
                CHECK_AND_ADD,
                1,  # number of keys that follow
                self._build_key(identifier),
                time.time(),
                self.window_seconds,
                self.max_requests,
                uuid.uuid4().hex,  # unique, so two requests at the same instant both count
            )
            if not allowed:
                metrics.increment("rate_limit_rejections")
            return bool(allowed)
        except Exception as e:
            logger.warning("rate_limit_check_failed", identifier=identifier, error=str(e))
            return True

    async def get_remaining(self, identifier: str) -> int:
        try:
            key = self._build_key(identifier)
            now = time.time()
            window_start = now - self.window_seconds
            count = await self.client.zcount(key, window_start, now)
            return max(0, self.max_requests - count)
        except Exception as e:
            logger.warning("rate_limit_remaining_failed", identifier=identifier, error=str(e))
            return self.max_requests
