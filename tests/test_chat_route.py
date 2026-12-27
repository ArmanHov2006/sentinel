"""Tests for what the chat route hands to the judge and to the rate limiter."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sentinel.api.dependencies import verify_api_key
from sentinel.api.v1.chat import router
from sentinel.core.auth import APIKeyData
from sentinel.domain.models import (
    ChatResponse,
    FinishReason,
    Message,
    PIIEntity,
    PIIType,
    Role,
    TokenUsage,
)
from sentinel.shield.pii_shield import PIIAction, PIIShield

EMAIL = "jane@example.com"


class EmailDetector:
    """Finds one known address, so the test needs no language model."""

    def detect_in_messages(self, messages):
        found = {}
        for i, message in enumerate(messages):
            start = message["content"].find(EMAIL)
            if start >= 0:
                found[i] = [PIIEntity(PIIType.EMAIL, EMAIL, start, start + len(EMAIL), 1.0)]
        return found


class FakeProvider:
    async def route(self, request):
        return ChatResponse(
            request_id="r1",
            message=Message(role=Role.ASSISTANT, content="Done"),
            model=request.model,
            provider="fake",
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1),
            latency_ms=1.0,
        )

    async def stream(self, request):
        yield "Done"


class FakeJudge:
    def __init__(self):
        self.seen = []

    async def evaluate(self, user_message, assistant_response):
        self.seen.append(user_message)


class FilledRedisCache:
    """Has an answer for every request."""

    def generate_key(self, model, messages, temperature):
        return "key"

    async def get(self, key):
        return {
            "id": "c1",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-4o-mini",
            "choices": [{"message": {"role": "assistant", "content": "Cached"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }


class FilledSemanticCache:
    """Has an answer for every request."""

    def lookup(self, query):
        return "Cached"

    def store(self, query, response, model):
        pass


class FakeLimiter:
    max_requests = 10
    window_seconds = 60

    def __init__(self, allow=True):
        self.allow = allow
        self.seen = []

    async def is_allowed(self, identifier):
        self.seen.append(identifier)
        return self.allow

    async def get_remaining(self, identifier):
        return 9


@pytest.fixture
def app():
    app = FastAPI()
    app.include_router(router)
    return app


def _use_key(app, key_hash):
    key = APIKeyData(key_hash=key_hash, key_prefix="sk", name="n", owner="o", created_at="")
    app.dependency_overrides[verify_api_key] = lambda: key


def _ask(app, text, stream=False):
    body = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": text}],
        "stream": stream,
    }
    return TestClient(app).post("/v1/chat/completions", json=body)


# Every way a request can be answered calls the judge from its own line of code.
@pytest.mark.parametrize(
    ("state", "stream", "answer"),
    [
        pytest.param({"router": FakeProvider()}, False, "Done", id="provider"),
        pytest.param({"router": FakeProvider()}, True, "Done", id="streaming"),
        pytest.param({"cache": FilledRedisCache()}, False, "Cached", id="redis-cache"),
        pytest.param(
            {"semantic_cache": FilledSemanticCache()}, False, "Cached", id="semantic-cache"
        ),
        pytest.param({}, False, "You said", id="mock-reply"),
    ],
)
def test_judge_gets_the_redacted_message(app, state, stream, answer):
    for name, value in state.items():
        setattr(app.state, name, value)
    app.state.pii_shield = PIIShield(action=PIIAction.REDACT, detector=EmailDetector())
    app.state.judge_evaluator = FakeJudge()
    response = _ask(app, f"Write to {EMAIL} for me", stream=stream)
    assert response.status_code == 200
    assert answer in response.text
    assert app.state.judge_evaluator.seen == ["Write to [EMAIL] for me"]


def test_refused_request_gets_a_429(app):
    app.state.rate_limiter = FakeLimiter(allow=False)
    response = _ask(app, "Hi")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"


def test_two_keys_behind_one_address_have_separate_limits(app):
    limiter = app.state.rate_limiter = FakeLimiter()
    for key_hash in ("hash-a", "hash-b"):
        _use_key(app, key_hash)
        _ask(app, "Hi")
    assert limiter.seen == ["key:hash-a", "key:hash-b"]


def test_without_a_key_the_limit_is_per_address(app):
    limiter = app.state.rate_limiter = FakeLimiter()
    _ask(app, "Hi")
    assert limiter.seen == ["ip:testclient"]
