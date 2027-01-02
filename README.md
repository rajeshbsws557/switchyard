# Switchyard

> **The gateway you can read in one sitting and run in one minute.**

A local AI gateway for Claude Code with provider fallback. It runs on your
own computer, exposes one endpoint and one auto-generated gateway key, and
routes requests across your own provider accounts (OpenRouter, Requesty,
Kilo Gateway, Groq, Gemini, DeepSeek, Cerebras, OpenAI, Ollama). If a
provider errors before streaming starts, returns a malformed response, or
is rate-limited (HTTP 429), the router automatically tries the next
provider in your chain and puts the failing one on cooldown. If a stream
dies mid-response, Switchyard sends the client an explicit error instead
of pretending the partial answer completed — it cannot fall back once
tokens have already been delivered.

Pure Python 3 standard library — no `pip install`, no VPS, no account with
this project. Your keys never leave your machine except to the providers
you configure.

## Why Switchyard? How it differs

Most LLM gateways are built for teams: LiteLLM and Bifrost add budgets, virtual keys and load balancing, but they bring databases, Docker and configuration you operate. Hosted routers such as Portkey and OpenRouter remove the servers, but your keys and traffic leave your machine and you pay their fees. Claude Code Router is the closest cousin — a local gateway for one developer.

Switchyard takes the smallest useful slice of that idea, for one developer on one machine:

- **Zero dependencies.** One Python file, standard library only. No `pip install`, no Docker, no database, no Node.
- **Setup wizard for non-experts.** Paste provider keys into a web page, set the fallback order with arrows, press Done. No YAML to learn.
- **Windows-first.** `.bat` launchers, tested on Windows, where most gateways treat it as an afterthought.
- **Keys stay on localhost.** No hosted account, no telemetry, and the whole gateway is auditable in a single file.

| | Switchyard | LiteLLM | Bifrost | Portkey / OpenRouter | Claude Code Router |
|---|---|---|---|---|---|
| Built for | One developer, one machine | Teams | Teams | Anyone (hosted) | One developer |
| Runs | Localhost, one Python file | Your servers + database | Your servers (Go) | Their cloud | Localhost |
| Dependencies | None (Python stdlib) | Python packages, Postgres/Redis for full features | Go binary / Docker | None (account + fees) | Node / desktop app |
| Setup | Web wizard, paste keys | Config files | Config / dashboard | Sign up | Config files |
| Keys | Never leave your machine | Your infrastructure | Your infrastructure | Leave your machine | Your machine |
| Budgets / analytics / load balancing | No | Yes | Yes | Yes | Partial |

Honest limits: Switchyard supports fewer providers than the big gateways, has no budgets, analytics or load balancing, and is single-user by design. If you need team governance or high-throughput routing, use LiteLLM or Bifrost. If you want a local fallback chain for Claude Code that you can read end to end and run in a minute, that is exactly what Switchyard is for.

## Requirements

- Python 3.9 or newer (`python3 --version`, or `py --version` on Windows)
- At least one provider API key (see Configuration), or a local
  [Ollama](https://ollama.com) install for fully local models
- Optional: [Claude Code](https://docs.anthropic.com/en/docs/claude-code)
  or any OpenAI-compatible client (Cline, Cursor, Continue, ...)

## Architecture

```mermaid
flowchart LR
    CC[Claude Code<br/>Anthropic format] -->|POST /v1/messages| R[Switchyard<br/>127.0.0.1:8787]
    OC[Other clients<br/>OpenAI format] -->|POST /v1/chat/completions| R
    R -->|model=auto: try in order| P1[Provider 1<br/>your API key]
    R -.->|on error / 429 + cooldown| P2[Provider 2]
    R -.->|final fallback| P3[Provider 3 / Ollama]
```

- Anthropic format: `POST /v1/messages` (what Claude Code uses)
- OpenAI format: `POST /v1/chat/completions` (Cline, Cursor, etc.)
- Streaming and tool calling are translated between the two formats.
  Translation is practical, not lossless: for example Anthropic prompt
  caching (`cache_control`) is not forwarded to OpenAI-compatible
  providers, and streamed token counts are estimates when the provider
  does not report usage. Reasoning does round-trip: an upstream
  `reasoning_content` / `reasoning` field becomes an Anthropic
  `thinking` block (empty `signature` — upstream reasoning has none, so
  do not replay that history to the real Anthropic API), and assistant
  thinking blocks are sent back upstream as `reasoning_content`, which
  thinking-mode providers with tools require. `redacted_thinking`
  blocks are dropped; they have no upstream equivalent.
- `GET /health` for status checks (no key needed, localhost Host only)
  returns just `{"status": "ok"}`. Send the gateway key
  (`Authorization: Bearer <key>`) for the detail view: configured
  providers, fallback chain, cooldowns, uptime, in-flight and total
  request counts. Operational detail is not handed to unauthenticated
  callers. `GET /v1/models` requires the gateway key.
- `POST /v1/messages/count_tokens` returns a local estimate (header
  `X-Switchyard-Estimated: true`), not a provider count: Switchyard has
  no upstream tokenizer, so system/messages/tools are weighted by
  script (non-ASCII text tokenises denser than ASCII) and images use a
  fixed ~1,600-token reserve instead of counting their base64 bytes.
  Good enough for Claude Code's `/context` and compaction timing; not a
  billing number.
- A localhost-only setup wizard at `/setup` for entering keys and ordering
  the fallback chain. Requests with a non-localhost `Host` header are
  rejected, which blocks DNS-rebinding pages from reaching it.

## Quick start

```bash
git clone https://github.com/rajeshbsws557/switchyard.git
cd switchyard
```


Windows: double-click `start.bat`. It creates `.env` on first run, starts
the server, and opens the setup wizard in your browser once the server is
listening (at the `HOST`/`PORT` from `.env`, if you changed them). Add your provider
keys, order the chain, press **Done — Save & Restart**, then double-click
`claude-code.bat` to launch Claude Code through the router.

Linux/macOS:

```bash
cp .env.example .env   # fill in your provider keys
python3 server.py      # or ./start.sh
python3 server.py --open-setup   # also open the setup wizard in a browser
```

Verify it is up: `curl http://127.0.0.1:8787/health`. On first run a
gateway key is auto-generated, saved to `.gateway_key`, and printed in the
terminal. Keep the server window open while you work; stop it with Ctrl+C.
To rotate the gateway key: stop the server, run
`python3 server.py --generate-key`, then restart it — a running server
keeps its old key until restarted. If you set `GATEWAY_API_KEY` in `.env`
(minimum 32 characters), that value takes precedence over `.gateway_key`;
rotate by editing `.env` and restarting.

## Using it with Claude Code

The launcher sets everything up from the same configuration the
server uses — `GATEWAY_API_KEY` from `.env` when set, otherwise
`.gateway_key`, plus `HOST`/`PORT` from `.env` — so there is no key
to copy by hand:

```bash
python3 server.py --claude            # extra args pass through
python3 server.py --claude -p "explain this repo"
```

On Windows, double-clicking `claude-code.bat` does the same thing.
Provider keys are removed from Claude Code's environment before it
starts, so its shell tools cannot read them. It warns (but still
launches) if the server does not seem to be running.

Manually, the equivalent is:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export ANTHROPIC_AUTH_TOKEN=<your gateway key>
export ANTHROPIC_MODEL=auto
export ANTHROPIC_SMALL_FAST_MODEL=auto
claude
```

`auto` means smart routing along `FALLBACK_CHAIN` in `.env`. To pin a
specific model, use `provider/model`, for example `deepseek/deepseek-flash`.

## Configuration

All settings live in `.env` (copy `.env.example` to start; the setup
wizard edits the same file). You only need keys for providers in your
chain. Ollama needs no key and Kilo free models work without one,
but neither is enabled until you turn it on in `/setup` or add it
to `FALLBACK_CHAIN` — a fresh install reports no configured
providers rather than claiming ones you never set up.

| Variable | Default | What it does |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Bind address. Keep it localhost — see Security. |
| `PORT` | `8787` | Port the gateway listens on. |
| `FALLBACK_CHAIN` | see `.env.example` | Comma-separated `provider/model` list tried in order for `model=auto`. Strongest first. |
| `COOLDOWN_SECONDS` | `300` | Default cooldown after a 429 (a provider `Retry-After` overrides it, capped at 900s). Auth/not-found/5xx failures also cool down with backoff. |
| `UPSTREAM_TIMEOUT_SECONDS` | `180` | How long to wait for one provider before giving up. |
| `REQUEST_DEADLINE_SECONDS` | `120` | Total budget across the whole fallback chain for one request. |
| `STREAM_KEEPALIVE_SECONDS` | `15` | Send an SSE keepalive (Anthropic `ping` / OpenAI comment) after this many seconds with nothing sent to the client, so slow reasoning models do not look like a dead connection. `0` disables. |
| `GATEWAY_API_KEY` | auto-generated | Optional fixed gateway key (min 32 chars); leave unset to use `.gateway_key`. |
| `OPENROUTER_API_KEY` / `REQUESTY_API_KEY` / `KILO_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY` / `DEEPSEEK_API_KEY` / `CEREBRAS_API_KEY` / `OPENAI_API_KEY` | — | One key per provider you use. Kilo free models work without a key (other Kilo models need one); a key raises its limits. |
| `<PROVIDER>_BASE_URL` | provider default | Advanced override, e.g. `OLLAMA_BASE_URL=http://127.0.0.1:11434/v1`. |

## Troubleshooting

- **"could not start ... Address already in use"** — another copy is
  running, or something else uses port 8787. Stop it, or set a different
  `PORT` in `.env` (and update your client's base URL to match).
- **"Invalid or missing gateway API key" (401)** — your client's token
  does not match the gateway key: `GATEWAY_API_KEY` in `.env` if you
  set one (it takes precedence), otherwise `.gateway_key`.
  `claude-code.bat` / `python3 server.py --claude` read the same
  source the server does, so prefer them over copying a key by hand,
  and make sure `ANTHROPIC_API_KEY` is unset so Claude Code does not
  prefer it.
- **"Configured providers: none yet"** — nothing is set up yet. Add at
  least one `*_API_KEY` to `.env`, or enable a provider (Kilo free
  models and local Ollama need no key) in the `/setup` wizard.
- **Every provider fails / 429s** — test each key in the wizard, confirm
  the model IDs in `FALLBACK_CHAIN` still exist in each provider's
  catalog, and put a dependable pay-as-you-go model last.
- **Claude Code warns about credentials** — both `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN` are set. Unset `ANTHROPIC_API_KEY` in that shell.
- **Setup page refuses to open (403/421)** — by design it only works from
  the same computer with a localhost address: `http://127.0.0.1:8787/setup`.
  A custom hostname pointing at 127.0.0.1 is rejected (DNS-rebinding
  protection).
- **502 "All providers failed"** — every candidate errored (dead key,
  missing model, provider down). Upstream error details are deliberately
  not forwarded to the client; test each provider in `/setup` to find the
  broken one. A 429 means every candidate was rate-limited.
- **Slow first token** — a provider may be timing out before fallback.
  Lower `UPSTREAM_TIMEOUT_SECONDS`, or move it later in the chain.

## Security notes

- **Localhost only.** The server binds to `127.0.0.1` by default, the
  setup wizard only opens from your own machine, and requests carrying a
  non-localhost `Host` header are rejected (421) so a DNS-rebinding web
  page cannot read the gateway key or rewrite your config. The gateway
  key is not rendered into the setup page; it is revealed only on an
  explicit click. Do not expose it to a network or the internet — anyone
  who can reach it can spend your keys.
- **Logging.** Prompts are not logged, and there is no log file to
  rotate: log lines go to stderr only, so redirect them yourself if you
  want them kept. Every line is timestamped and credential-redacted,
  control characters are escaped (a crafted request path cannot inject
  terminal escape codes or forge log lines), and lines are
  length-capped. Access lines are `METHOD /path STATUS` — path only,
  never the query string, where tokens tend to end up. Fallback lines
  contain only the provider/model and HTTP status; upstream error
  bodies (which can echo key prefixes) are never forwarded to clients
  or written to logs.
- **Browser clients.** A local web UI (another localhost port) can call
  `/v1/*` and `/health`: CORS preflights are answered for loopback
  origins only (`localhost`, `127.0.0.1`, `[::1]`, any port), echoing
  the exact origin, never `*`. Public websites get no CORS grant, and
  `/setup` / `/admin` are never CORS-enabled, so a random web page
  cannot reach the key-reveal or config endpoints from your browser.
  The gateway key is still required on every real request.
- **Keys stay local.** Provider keys live in your `.env`; the gateway key
  lives in `.gateway_key`. Both are gitignored. Never commit or share them.
- **Rotate if exposed.** If a key appears in a screenshot, zip, or repo,
  treat it as compromised: generate a new gateway key and rotate the
  provider key in that provider's dashboard.
- Use one account per provider, as each provider's terms require. This
  tool routes between your own accounts; it does not pool other people's.

## Honest limits

- Claude Code's system prompt is large, so small provider quotas can be
  exhausted quickly, and smaller models' tool calling is less reliable
  than Claude's. Put your strongest provider first and a dependable
  pay-as-you-go model last so work does not stop mid-task.
- Provider model IDs, quotas, and pricing change often — check each
  provider's catalog and terms. Check data-use policies before sending
  private code to any provider.
- This is a personal, single-user tool, provided as-is under the MIT
  license. It has automated tests (`python3 -m unittest discover -s tests`)
  and CI, but it is not a hardened multi-tenant gateway: no budgets,
  analytics, load balancing, or per-client rate limiting. See
  [CHANGELOG.md](CHANGELOG.md) for the 2026-12-21 security/reliability
  hardening pass.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Rajesh Biswas.
