# Sentinel

**An LLM gateway in FastAPI that adds PII checks, prompt-injection rules, rate limiting, caching and a circuit breaker in front of OpenAI.**

![Python 3.11](https://img.shields.io/badge/python-3.11-blue.svg)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

Sentinel is a FastAPI service that takes OpenAI-style chat requests and forwards them to OpenAI. Before the call it checks the request for PII and prompt-injection patterns and applies a rate limit. It caches identical non-streaming replies in Redis, wraps each provider call in a circuit breaker, and retries non-streaming calls. API-key authentication and an LLM judge are optional and off by default.

---

## How a request is handled

These are the steps in `src/sentinel/api/v1/chat.py`, in order:

1. **API-key check (optional, off by default).** When `REQUIRE_AUTH=true`, the Bearer key is checked against SHA-256 hashes in Redis, along with revoked keys, a token budget (named monthly, but nothing resets the counter) and the key's list of allowed models.
2. **Rate limit.** A Redis sliding window, 100 requests per 60 seconds by default. It counts per API key when `REQUIRE_AUTH=true`, otherwise per client IP. One Lua script counts and adds in a single step, so requests that arrive together cannot slip past the limit.
3. **PII check.** Microsoft Presidio checks every message. The action is `block`, `redact` (default) or `warn`. With `redact`, every later step gets only the redacted text, the judge included. With `warn`, they all get the original.
4. **Prompt-injection check.** 8 weighted regex rules run over the user messages.
5. **Semantic cache lookup.** A FAISS lookup runs here, but it never hits (see Known limits).
6. **Streaming requests** go to the provider here and return. They skip the exact cache and the retries. The judge, if it is on, scores the full reply at the end.
7. **Exact cache lookup.** Redis, keyed by a SHA-256 hash of the model, messages and temperature.
8. **Provider call.** OpenAI, through a circuit breaker and retry with backoff.
9. **Cache write.** The reply is stored in Redis for 1 hour.
10. **LLM judge (optional, off by default).** A background task scores the reply and saves the result in Redis.

If no provider key is set, step 8 is replaced by a mock reply: `You said: <last message>`. A streaming request with no key gets a fixed test stream instead: `Hello world this is a test.`

---

## Features

### Security
- **PII check**: Microsoft Presidio, looking for names, emails, phone numbers, locations, dates, credit cards, US social security numbers and IP addresses (the default entity list in `shield/pii_detector.py`). Overlapping findings are merged before redacting. Set `PII_ACTION` to `block`, `redact` (default) or `warn`.
- **Prompt-injection rules**: 8 weighted regex rules. The risk score is 1 minus the product of (1 minus w) over the matched rules' weights w. The app blocks at 0.9 and warns at 0.7, and four rules weigh 0.9 or more, so any one of them blocks on its own.
- **API-key auth (optional)**: keys start with `sk-sent-` and are stored as SHA-256 hashes in Redis. Each key can have a list of allowed models and a token budget (named monthly, but nothing resets it). Keys are created, listed and revoked through `/admin/keys` with the master key.

### Caching and streaming
- **Redis exact-match cache** for non-streaming requests (SHA-256 key, 1-hour TTL).
- **Server-sent-event streaming** for OpenAI replies. Each chunk carries only the delta text (`choices[].delta.content`), not the full OpenAI chunk format.

### Resilience
- **Circuit breaker**: one per provider, with three states (closed, open, half-open). It opens after 3 failures in a row. After 30 seconds it moves to half-open and lets calls through again. One success closes it, and one more failure opens it again.
- **Retry with backoff**: exponential backoff with jitter, set by `RETRY_MAX_ATTEMPTS`, `RETRY_BASE_DELAY` and `RETRY_MAX_DELAY`. It applies to non-streaming calls and retries on any exception.

### Observability
- **Logs**: structlog, with JSON output when `SENTINEL_ENV` is not `development` (coloured console output otherwise). Each request gets an ID from `X-Request-ID` or a new UUID; it is added to every log line and returned as a header.
- **Prometheus metrics** at `/prometheus`: request count, latency and in-flight requests.
- **JSON snapshot** at `/metrics`: cache hits and misses, PII and injection counts, rate-limit rejections and circuit-breaker trips.
- **OpenTelemetry tracing** with OTLP export. Set `OTEL_EXPORTER_ENDPOINT` to reach a collector.

---

## Quick Start

### 1. Clone and set keys

```bash
git clone https://github.com/ArmanHov2006/sentinel.git
cd sentinel
cp .env.example .env
```

Put your OpenAI key in `.env` as `OPENAI_API_KEY`. Docker Compose reads it when the containers start, so set it before step 2. Without a real key, leave `OPENAI_API_KEY` empty in `.env`. The placeholder copied from `.env.example` counts as a key, so the request goes to OpenAI, fails, and returns a 503. With the value empty, the gateway answers with a mock reply.

### 2. Start

```bash
docker compose up -d
```

This builds the image and starts Sentinel, Redis, Prometheus, Grafana, an OpenTelemetry collector and Tempo. The first build is large (it installs FAISS, sentence-transformers and Presidio), and a sentence-transformers model downloads when the app starts. `make up` runs the same command with `docker-compose`.

### 3. Send a request

```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4",
    "messages": [{"role": "user", "content": "Hello, how are you?"}]
  }'
```

With no provider key set, the reply content is `You said: Hello, how are you?`.

---

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `OPENAI_API_KEY` | none | OpenAI API key |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | OpenAI base URL |
| `ANTHROPIC_API_KEY` | none | Registers the Anthropic provider (not shown to work, see Known limits) |
| `REDIS_HOST` | `localhost` | Redis server hostname |
| `REDIS_PORT` | `6379` | Redis server port |
| `SENTINEL_ENV` | `development` | `development` turns on open CORS and console logs; any other value gives JSON logs and HSTS |
| `RATE_LIMIT_MAX_REQUESTS` | `100` | Requests allowed per window, per API key or client IP (see step 2) |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Rate-limit window |
| `REQUIRE_AUTH` | `false` | Turn on API-key authentication |
| `SENTINEL_MASTER_KEY` | none | Master key for the `/admin/keys` routes (needed for them whether or not auth is on) |
| `PII_ACTION` | `redact` | PII handling: `block`, `redact` or `warn` (lowercase) |
| `ENABLE_JUDGE` | `false` | Turn on the LLM judge (also needs `OPENAI_API_KEY`) |
| `JUDGE_MODEL` | `gpt-4o-mini` | Model the judge uses |
| `OTEL_ENABLED` | `true` | Turn on OpenTelemetry tracing |
| `OTEL_EXPORTER_ENDPOINT` | `http://localhost:4317` | OTLP gRPC endpoint for traces |

---

## API Reference

Swagger documentation is at **[/docs](http://localhost:8000/docs)** when the server is running.

| Endpoint | Description |
|----------|-------------|
| `POST /v1/chat/completions` | OpenAI-style chat completions |
| `GET /health` | Health check: Redis ping and each circuit breaker's state |
| `GET /metrics` | JSON snapshot of in-memory counters |
| `POST /metrics/reset` | Resets the counters and breakers and flushes the Redis database |
| `GET /prometheus` | Prometheus metrics |
| `GET /dashboard` | A static page that shows the JSON metrics and health |
| `POST /admin/keys` | Create an API key (needs the master key) |
| `GET /admin/keys` | List API keys (needs the master key) |
| `DELETE /admin/keys/{prefix}` | Revoke an API key by prefix (needs the master key; see Known limits) |

---

## Tests

```bash
pip install -r requirements.txt
pytest
```

There are 116 pytest test functions in `tests/`. The rate-limiter tests run the real Lua script on `fakeredis`, an in-memory Redis. The other Redis tests use a mocked client, and the API tests do not start the app's Redis connection. CI still starts a Redis service. `test_pii_detector.py` runs Presidio's pattern rules without a language model. `test_presidio.py` loads the spaCy model `en_core_web_sm`, which `requirements.txt` does not install. The tests cover auth, the rate limiter, the cache, the circuit breaker, retry, the PII check, the text the judge receives, the providers and the API routes. The GitHub Actions workflow runs ruff, pytest, bandit and a Docker build with a health check. Its pytest step skips `test_presidio.py`, `test_api_endpoints.py` and `test_anthropic_provider.py` (20 of the 116 functions). `make test` runs pytest inside the container, but `.dockerignore` leaves out `tests/`, so it finds no tests.

---

## Known limits

- **Semantic cache never hits.** The FAISS index is only written to after a lookup has already hit (`chat.py`), so it stays empty. The embedding model still loads at startup.
- **Failover is not shown to work.** The router tries OpenAI first for every model, then sends the same model name (for example `gpt-4`) to Anthropic. There is no model-name conversion and no test of this path.
- **Anthropic provider is not shown to work.** It registers when `ANTHROPIC_API_KEY` is set. Its unit tests use mocked settings and responses and make no real API calls, and CI skips `test_anthropic_provider.py`. `scripts/test_anthropic_live.py` calls the live API, but nothing in the repo records a result. Every request sends the header `anthropic-version: 2025-04-14`, which may not be a valid version.
- **Cost for real provider replies is recorded as $0.** The providers do not set the model on the token usage they return, so the price lookup falls back to zero. The price table also has no entry for `gpt-4`.
- **Grafana has no dashboards.** The compose file starts a stock Grafana container with no data source or dashboard, and the Prometheus container has no config to scrape Sentinel.
- **Traces do not reach the collector in Compose.** `docker-compose.yml` does not set `OTEL_EXPORTER_ENDPOINT`, so the app sends to `localhost` inside its own container.
- **Fail open when Redis is down.** If Redis is unreachable at startup, the rate limiter is skipped. With `REQUIRE_AUTH=true`, a request still needs a Bearer key, but any key value is accepted. If Redis fails later, the rate limiter still lets requests through, but auth fails the request with an error.
- **PII check can be skipped.** If Presidio fails to start, the shield is turned off and requests pass unchecked, to the provider and to the judge. The detector loads the spaCy model `en_core_web_lg` or `en_core_web_sm`, and the Docker image installs neither, so whether the check starts in Docker has not been tested.
- **PII check misses some things and hides others by mistake.** A card number with a mistyped digit, or written with dots (`4111.1111.1111.1111`), is not recognised, and a short IPv6 address keeps its last part. A four-part version number such as `1.2.3.4` is hidden as an IP address. With the small spaCy model, many plain numbers are hidden as dates.
- **Every API key has the same rate limit.** Each key stores a `rate_limit_rpm` value, but the rate limiter does not read it.
- **`POST /metrics/reset` has no auth** and runs Redis `FLUSHDB`, which also deletes API keys and rate-limit data.
- **Mock replies are cached.** With no provider key, the `You said: ...` reply is stored in the Redis cache.
- **Some counters stay at 0.** In the `/metrics` JSON, the request count and response times are never updated. In Prometheus, the request-count and latency metrics always have provider and model set to `unknown`.
- **No tests** cover the injection detector, router, semantic cache, the judge's scoring, cost code or telemetry.
- **Revoking a key cannot target one key.** Each key's stored prefix is its first 8 characters, which is always `sk-sent-`, so `DELETE /admin/keys/{prefix}` revokes the first key the Redis scan finds.
- **`.env.example`** lists `GROQ_API_KEY`, which `config.py` defines but nothing reads (`scripts/run_groq_test.ps1` is out of date). Its `PII_ACTION`, `REDIS_HOST` and `REDIS_PORT` lines are not read in a local run, because those settings read only real environment variables, not `.env`.

---

## License

MIT License. See [LICENSE](LICENSE) for details.
