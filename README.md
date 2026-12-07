# Otari Pipeline

Bulk registration pipeline and OpenAI-compatible aggregation gateway for
[otari.ai](https://otari.ai) (Mozilla AI's hosted AI gateway).

Two independent parts:

1. **Registration pipeline** — headless-Chrome AWS WAF token harvesting, same-origin
   signup, Outlook mailbox verification via Microsoft Graph, API-key extraction,
   and a resumable pipelined batch runner.
2. **Aggregation gateway** — an OpenAI-compatible endpoint over a pool of `otk_` keys
   with sticky sessions, weighted selection, circuit breakers, per-key rate limits,
   proxy rotation, balance refresh and a WebUI dashboard.

```
┌─────────────┐   ┌──────────────┐   ┌──────────────┐   ┌───────────────┐
│ mailbox pool│──▶│ otari_waf.py │──▶│  signup API  │──▶│ verify e-mail │
│ (Outlook)   │   │ WAF token    │   │ (same origin)│   │ (Graph API)   │
└─────────────┘   └──────────────┘   └──────────────┘   └───────┬───────┘
                                                                 ▼
┌─────────────┐   ┌──────────────┐   ┌──────────────┐   ┌───────────────┐
│ WebUI :8077 │◀──│ gateway.py   │◀──│ accounts.jsonl│◀─│ otk_ API keys │
│ dashboard   │   │ key pool     │   │ (key store)   │   │ + $ credit    │
└─────────────┘   └──────────────┘   └──────────────┘   └───────────────┘
```

## Components

| File | Purpose |
|---|---|
| `otari_waf.py` | Mints `x-aws-waf-token` by running AWS WAF's official `challenge.js` inside headless Chrome via CDP. |
| `otari_signup_probe.py` | End-to-end single-account probe: signup → mailbox poll → verify → session → key → wallet. |
| `otari_verify_only.py` | Recovery helper: verify + key + wallet for an already-signed-up address. |
| `otari_batch.py` | Sequential batch runner (simple, slower). |
| `otari_batch_fast.py` | Pipelined runner: signup worker(s) and a verify worker run in parallel; resumable, adaptive pacing, Chrome self-healing, multi-worker + per-worker proxy. |
| `otari_mail_watch.py` | Watches for upstream mail-delivery recovery; auto-restarts the batch when verification mail flows again. |
| `gateway.py` | OpenAI-compatible aggregator with pool risk controls and embedded WebUI. |
| `otari_webui_shot.py` | Dev utility: screenshots the gateway dashboard. |
| `Dockerfile` / `docker-compose.yml` | Container packaging for the gateway. |

## Gateway features (modeled on workbuddy2api's pool design)

- **Sticky sessions** — a conversation (header / `metadata.conversation_id` /
  content-derived key) binds to one upstream key for 30 min. Keeps upstream
  prefix-cache hits and avoids account churn.
- **Selection strategies** — `weighted` (Top-N by weight, then lottery),
  `round_robin`, `sequential`. Switchable at runtime from the WebUI or
  `POST /admin/strategy`.
- **Risk controls** — circuit breaker on 401/402/403 (exponential, capped),
  degrade tier on consecutive failures (no stacking), soft cooldown on 429,
  per-key in-flight cap, per-key requests-per-minute window, credit-floor
  hard block, coexisting cooldowns take the longer deadline.
- **Proxy rotation** — optional proxy list; failed proxies cool down.
- **Cost optimisation** — `prompt_cache_key` injection (per-conversation,
  isolated per key), models list cached.
- **Balance refresh** — logs into each account and reads `/wallet`; manual
  button + 30-minute background cycle.
- **WebUI** — glass-card dashboard: pool table with balances and weights,
  request sparkline, live log, chat-style test panel.

## Quick start

```bash
# 1. Gateway (Docker)
cp config.example.json gateway.json     # edit api_key / admin_password
docker compose up -d --build            # → http://localhost:8077

# 2. Registration (needs a Linux box with Chrome + a mailbox reader)
#    Prepare a 4-column mailbox file: email----password----client_id----refresh_token
python3 otari_batch_fast.py --limit 10 --pace 50
```

### Mailbox reader

The pipeline expects an HTTP shim at `http://127.0.0.1:7777/api/mail` accepting
`{"email", "url", "refresh_token"}` and proxying Microsoft Graph
(`https://graph.microsoft.com/v1.0/...`). Any Graph-capable helper works; the
scripts only need the JSON message list back.

### WAF token

`otari_waf.py` drives a headless Chrome over CDP:

```bash
python3 otari_waf.py            # prints the token
python3 otari_waf.py --json     # {"token": ..., "ua": ...}
```

The token is IP-bound: the browser and the subsequent HTTP calls must leave
from the same address. With `--proxy` both do.

## Configuration (`gateway.json`)

See `config.example.json`. Key knobs:

| Key | Default | Meaning |
|---|---|---|
| `api_key` | `q` | Bearer key for `/v1/*` |
| `admin_password` | `q` | WebUI login |
| `selection_strategy` | `weighted` | `weighted` / `round_robin` / `sequential` |
| `top_n` | 5 | Weighted lottery candidate depth |
| `max_in_flight_per_key` | 3 | Per-key concurrency cap |
| `max_in_flight_global` | 16 | Global concurrency cap |
| `breaker_threshold` | 3 | Consecutive auth failures → breaker |
| `degrade_threshold` | 5 | Consecutive any-failures → degrade |
| `max_rpm_per_key` | 60 | Per-key requests/minute |
| `credit_floor` | 0.2 | Keys at/below this stop taking traffic |
| `sticky_ttl` | 1800 | Session bind TTL (seconds) |
| `proxies` | `[]` | e.g. `["http://127.0.0.1:7890"]` |

## Notes on upstream behaviour (measured)

- Signup must go to the **same origin** (`https://otari.ai/api/v1/auth/signup`);
  the API host (`api.otari.ai`) rejects signup with
  `signup_verification_required`.
- A valid `x-aws-waf-token` header is mandatory; the silent challenge is
  solvable headless.
- Verification mail comes from `no-reply@mozilla.ai` and carries
  `https://otari.ai/dashboard/verify-email?region=us#token=...`.
- Re-signup for an unverified address sends an "already have an account" mail
  and **invalidates the previous link** — always filter by `receivedDateTime`.
- Upstream mail delivery is rate-limited independently of signup; when it
  stalls, no amount of retrying helps (see `otari_mail_watch.py`).
- `POST /api/v1/keys` is operator-only; users create keys at
  `POST /api/v1/organizations/me/keys`.

## Disclaimer

For research and interoperability testing. Respect the target service's terms
of use and local law; you are responsible for how you run this.
