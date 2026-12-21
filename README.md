# Switchyard

> **The gateway you can read in one sitting and run in one minute.**

A local AI gateway for Claude Code with provider fallback. It runs on your
own computer, exposes one endpoint and one auto-generated gateway key, and
routes requests across your own provider accounts (OpenRouter, Requesty,
Kilo Gateway, Groq, Gemini, DeepSeek, Cerebras, Ollama, OpenAI). If a
provider errors or is rate-limited (HTTP 429), the router automatically
tries the next provider in your chain and puts the failing one on cooldown.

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
- `GET /health` and `GET /v1/models` for status checks.
- A localhost-only setup wizard at `/setup` for entering keys and ordering
  the fallback chain.

## Quick start

```bash
git clone https://github.com/rajeshbsws557/switchyard.git
cd switchyard
```


Windows: double-click `start.bat`. It creates `.env` on first run, starts
the server, and opens the setup wizard in your browser. Add your provider
keys, order the chain, press **Done — Save & Restart**, then double-click
`claude-code.bat` to launch Claude Code through the router.

Linux/macOS:

```bash
cp .env.example .env   # fill in your provider keys
python3 server.py      # or ./start.sh
```

Verify it is up: `curl http://127.0.0.1:8787/health`. On first run a
gateway key is auto-generated, saved to `.gateway_key`, and printed in the
terminal. Keep the server window open while you work; stop it with Ctrl+C.
To rotate the gateway key: `python3 server.py --generate-key`.

## Using it with Claude Code manually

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
chain; Ollama needs no key.

| Variable | Default | What it does |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Bind address. Keep it localhost — see Security. |
| `PORT` | `8787` | Port the gateway listens on. |
| `FALLBACK_CHAIN` | see `.env.example` | Comma-separated `provider/model` list tried in order for `model=auto`. Strongest first. |
| `COOLDOWN_SECONDS` | `300` | How long a rate-limited provider is skipped. |
| `UPSTREAM_TIMEOUT_SECONDS` | `180` | How long to wait for one provider before giving up. |
| `GATEWAY_API_KEY` | auto-generated | Optional fixed gateway key; leave unset to use `.gateway_key`. |
| `OPENROUTER_API_KEY` / `REQUESTY_API_KEY` / `KILO_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY` / `DEEPSEEK_API_KEY` / `CEREBRAS_API_KEY` / `OPENAI_API_KEY` | — | One key per provider you use. Kilo works without a key; a key raises its limits. |
| `<PROVIDER>_BASE_URL` | provider default | Advanced override, e.g. `OLLAMA_BASE_URL=http://127.0.0.1:11434/v1`. |

## Troubleshooting

- **"could not start ... Address already in use"** — another copy is
  running, or something else uses port 8787. Stop it, or set a different
  `PORT` in `.env` (and update your client's base URL to match).
- **"Invalid or missing gateway API key" (401)** — your client's token
  does not match `.gateway_key`. Re-copy it, and make sure
  `ANTHROPIC_API_KEY` is unset so Claude Code does not prefer it.
- **"Configured providers: none yet"** — no provider keys found. Add at
  least one `*_API_KEY` to `.env`, or use the `/setup` wizard, then restart.
- **Every provider fails / 429s** — test each key in the wizard, confirm
  the model IDs in `FALLBACK_CHAIN` still exist in each provider's
  catalog, and put a dependable pay-as-you-go model last.
- **Claude Code warns about credentials** — both `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN` are set. Unset `ANTHROPIC_API_KEY` in that shell.
- **Setup page refuses to open (403)** — by design it only works from the
  same computer: `http://127.0.0.1:8787/setup`.
- **Slow first token** — a provider may be timing out before fallback.
  Lower `UPSTREAM_TIMEOUT_SECONDS`, or move it later in the chain.

## Security notes

- **Localhost only.** The server binds to `127.0.0.1` by default and the
  setup wizard only opens from your own machine. Do not expose it to a
  network or the internet — anyone who can reach it can spend your keys.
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
- This is a personal tool, provided as-is under the MIT license.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Rajesh Biswas.
