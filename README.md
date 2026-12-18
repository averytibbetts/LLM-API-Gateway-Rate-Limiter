# Rate Limiter for an LLM API Gateway

When several clients share one LLM API, a single busy client can use up all the capacity and slow everyone else down. This project is a small API gateway that prevents that: before handling a request, it asks a rate limiter whether that client is still within its limit, and turns the request away with `429 Too Many Requests` if it isn't.

The rate limiter is written in plain Python and supports two common rate-limiting algorithms:

| Policy | Algorithm | Rule |
|---|---|---|
| `policy_a` | Sliding window | At most `limit` requests in any `window_ms` milliseconds |
| `policy_b` | Token bucket | A bucket holds up to `capacity` tokens and refills at `refill_rate` tokens per second. Each request costs one token. |

Every client gets a separate limit for every endpoint, so `alice` on `/v1/chat` never uses up `bob`'s limit, or her own limit on `/v1/complete`.

## How it works

For every request, the gateway (`server.py`) calls `RateLimiter.check()`, which returns three things:

- **allowed**: whether the request can go ahead
- **remaining**: how many more requests would be accepted right now
- **reset_after_ms**: how many milliseconds until capacity frees up

The server sends `remaining` and `reset_after_ms` back in the `X-RateLimit-Remaining` and `X-RateLimit-Reset-Ms` headers, so clients know when to try again.

### Policy A: sliding window

The limiter remembers when each accepted request arrived. On every new request it first forgets the ones older than the window, then accepts the new request only if fewer than `limit` are left. Rejected requests aren't remembered, so they don't use up the limit. `reset_after_ms` is the time until the oldest remembered request leaves the window.

Example with `limit = 2` and `window_ms = 10000`:

| Time | Result | Why |
|---|---|---|
| 0 ms | allowed, 1 remaining, reset in 10000 ms | First request |
| 3000 ms | allowed, 0 remaining, reset in 7000 ms | The window is now full; the first request leaves it at 10000 ms |
| 3500 ms | rejected, reset in 6500 ms | Still full |

### Policy B: token bucket

Each client starts with a full bucket. Tokens are added back continuously over time, including fractions of a token, but the bucket never holds more than `capacity`. A request needs one whole token: if there is one, it's spent and the request goes ahead. If not, the request is rejected and nothing is spent. `reset_after_ms` is how long until the bucket has a whole token again.

Example with `capacity = 3` and `refill_rate = 0.5` (one token every 2 seconds):

| Time | Result | Why |
|---|---|---|
| 0 ms | allowed, 2 remaining | The bucket starts with 3 tokens |
| 0 ms | allowed, 1 remaining | |
| 0 ms | allowed, 0 remaining | |
| 0 ms | rejected, reset in 2000 ms | The bucket is empty, and one token takes 2 s |
| 1200 ms | rejected, reset in 800 ms | Only 0.6 of a token has refilled; the other 0.4 takes 800 ms |
| 2000 ms | allowed, 0 remaining | 0.6 + 0.4 = 1 whole token |

### Thread safety

`check()` and `stats()` can be called from several threads at once. A single lock makes sure only one check runs at a time, so two threads can never both take the last free slot, and the totals in `stats()` are always right.

## Running it

You need Python 3 (it's been tested on 3.11, 3.12 and 3.14). Install the dependencies:

```bash
pip install -r requirements.txt
```

`aiohttp` runs the server, and `httpx` and `pytest` are used by the tests. The rate limiter itself only uses Python's standard library.

Start the server, choosing a policy with the `STRATEGY` environment variable (`policy_a` is the default):

```bash
# macOS / Linux
STRATEGY=policy_a python3 server.py
```

```powershell
# Windows (PowerShell)
$env:STRATEGY = "policy_a"; python server.py
```

It listens on http://localhost:8080:

| Endpoint | What it does |
|---|---|
| `POST /v1/chat` | A pretend LLM endpoint, rate limited |
| `POST /v1/complete` | Another pretend LLM endpoint, with its own separate limits |
| `GET /stats` | The active policy, how many requests were allowed and rejected, and how many client/endpoint pairs are being tracked |

Clients identify themselves with an `X-Client-ID` header. Requests without one all share the client ID `anonymous`.

The limits are set at the top of `server.py`: 5 requests per 10 seconds for policy A, and a bucket of 5 tokens refilling at 0.5 tokens per second for policy B.

### Try it

Send a request as `alice` (on Windows, type `curl.exe` instead of `curl`):

```bash
curl -i -X POST http://localhost:8080/v1/chat -H "X-Client-ID: alice"
```

The first request goes through (some headers left out):

```http
HTTP/1.1 200 OK
X-RateLimit-Remaining: 4
X-RateLimit-Reset-Ms: 10000
X-RateLimit-Policy: policy_a

{"reply": "Hello from /v1/chat", "client": "alice", "policy": "policy_a"}
```

Under policy A, a 6th request within 10 seconds is rejected:

```http
HTTP/1.1 429 Too Many Requests
X-RateLimit-Remaining: 0
X-RateLimit-Reset-Ms: 9750
X-RateLimit-Policy: policy_a

Rate limit exceeded
```

The stats endpoint shows what happened:

```bash
curl http://localhost:8080/stats
```

```json
{"strategy": "policy_a", "total_allowed": 5, "total_rejected": 1, "active_keys": 1}
```

## Tests

The unit tests call the rate limiter directly, so they don't need the server:

```bash
python -m pytest
```

(Without pytest installed, `python -m unittest test_rate_limiter test_rate_limiter_extra` runs the same tests.)

- `test_rate_limiter.py`: the public tests that came with the project
- `test_rate_limiter_extra.py`: extra tests that swap in a fake clock, so the examples above can be checked exactly without waiting, plus a test where 8 threads compete for the same limit

`test_client.py` is an end-to-end check against the real server. Start the server in one terminal, then run this in another:

```bash
python test_client.py
```

It prints `ALL TESTS PASSED` when everything works. Restart the server before each run, because it expects the stats to start at zero.

## Project files

| File | What it is |
|---|---|
| `rate_limiter.py` | The `RateLimiter` class: both policies, the lock and the stats |
| `server.py` | The gateway: a small aiohttp server that calls the rate limiter |
| `test_rate_limiter.py` | Public unit tests |
| `test_rate_limiter_extra.py` | Extra unit tests |
| `test_client.py` | End-to-end test against the running server |
| `REFLECTION.essay` | Notes on the locking design, and how this could grow to run on many servers |
| `requirements.txt` | Python dependencies |

## Limitations

This is a small project, so a few things would need to change before real-world use:

- **One server only.** Limits live in the server's memory, so they reset when it restarts, and several servers wouldn't share them. A shared store such as Redis would fix this (see `REFLECTION.essay`).
- **Client IDs aren't checked.** Anyone can send any `X-Client-ID`, including someone else's, or a new one to get a fresh limit. A real gateway would identify clients by API key.
- **Memory keeps growing.** Every client/endpoint pair is remembered until the server stops.
- **It counts requests, not LLM tokens.** A huge prompt costs the same as a tiny one.
- **The LLM is pretend.** The endpoints reply `Hello from /v1/chat` instead of calling a real model.
