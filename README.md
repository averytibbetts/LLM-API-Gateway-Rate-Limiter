# Rate Limiter for an LLM API Gateway

A small, thread-safe rate limiter in front of a toy LLM API gateway. One busy client shouldn't be able to starve everyone else of capacity — this enforces a per-client, per-endpoint limit and returns `429 Too Many Requests` when it's exceeded.

**Stack:** plain Python (stdlib only) for the limiter, `aiohttp` for the server, `pytest`/`httpx` for tests.

## The two policies

| Policy | Algorithm | Rule |
|---|---|---|
| `policy_a` | Sliding window | At most `limit` requests in any `window_ms` |
| `policy_b` | Token bucket | Bucket of `capacity` tokens, refills at `refill_rate`/sec, 1 token per request |

Each `(client_id, endpoint)` pair is tracked independently — `alice` on `/v1/chat` never touches `bob`'s limit or her own limit on `/v1/complete`.

`RateLimiter.check()` returns `(allowed, remaining, reset_after_ms)`. The server echoes `remaining` and `reset_after_ms` as `X-RateLimit-Remaining` / `X-RateLimit-Reset-Ms` headers so clients know when to retry.

## Quick start

```bash
pip install -r requirements.txt

# macOS/Linux
STRATEGY=policy_a python3 server.py
# Windows (PowerShell)
$env:STRATEGY = "policy_a"; python server.py
```

Server listens on `http://localhost:8080`. `STRATEGY` is `policy_a` or `policy_b` (default `policy_a`). Clients identify themselves via `X-Client-ID` (defaults to `anonymous`). Limits are set at the top of `server.py`: 5 req / 10s for A, 5-token bucket @ 0.5 tokens/s for B.

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat`, `POST /v1/complete` | Rate-limited pretend LLM endpoints (each has its own limit) |
| `GET /stats` | Active policy + allowed/rejected counts + tracked key count |

```bash
curl -i -X POST http://localhost:8080/v1/chat -H "X-Client-ID: alice"
# -> 200, X-RateLimit-Remaining: 4, X-RateLimit-Reset-Ms: 10000

# ...5 more requests within 10s...
# -> 429 Too Many Requests, X-RateLimit-Remaining: 0

curl http://localhost:8080/stats
# -> {"strategy": "policy_a", "total_allowed": 5, "total_rejected": 1, "active_keys": 1}
```

## Design highlights

- **One lock, held across the whole decision.** `check()`/`stats()` are each a single read-modify-write on shared state; the lock makes that atomic so two threads can't both grab the last slot or double-count a rejection.
- **Monotonic clock.** Uses `time.monotonic()`, not wall-clock time, so an NTP step or manual clock change can't expire a window early or over-refill a bucket.
- **Tested under real contention, not just logic.** `test_rate_limiter_extra.py` runs 8 threads against one key with `sys.setswitchinterval` forcing interleaving, and asserts the exact admit count — this fails reliably if the lock is removed.
- **Why it doesn't scale past one process, and what would fix that** (lock striping, a Redis-backed atomic decision, degrade-on-store-failure) is written up in [`REFLECTION.essay`](REFLECTION.essay).

## Tests

```bash
python -m pytest                 # unit tests, no server needed
python test_client.py            # end-to-end, needs the server running in another terminal
```

`test_rate_limiter.py` + `test_rate_limiter_extra.py` cover both policies, edge cases, and the concurrency test above with a fake clock so timing assertions are exact instead of sleep-based.

## Known limitations

- In-memory, single-process — state is lost on restart and isn't shared across instances (see `REFLECTION.essay` for the Redis-backed path).
- `X-Client-ID` is self-reported, not authenticated.
- Tracked keys are never evicted (grows unbounded over long uptime).
- Counts requests, not LLM tokens — a huge prompt costs the same as a tiny one.
- `/v1/chat` and `/v1/complete` are stubs; no real model is called.

## Files

| File | Contents |
|---|---|
| `rate_limiter.py` | `RateLimiter` — both policies, locking, stats |
| `server.py` | aiohttp gateway that calls the limiter |
| `test_rate_limiter.py`, `test_rate_limiter_extra.py` | Unit tests |
| `test_client.py` | End-to-end test against the live server |
| `REFLECTION.essay` | Locking rationale + path to a multi-instance design |

## License

MIT — see [`LICENSE`](LICENSE).

## Credit

Inspired by and built on the problem statement and starter scaffolding from [LeetCode's Projects](https://leetcode.com/project/) section.
