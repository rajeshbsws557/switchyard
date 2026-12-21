# Rajesh AI Router

A local AI gateway for Claude Code with provider fallback. It runs on your
own computer, exposes one endpoint and one auto-generated gateway key, and
routes requests across your own provider accounts (OpenRouter, Requesty,
Kilo Gateway, Groq, Gemini, DeepSeek, Cerebras, Ollama, OpenAI). If a
provider errors or is rate-limited (HTTP 429), the router automatically
tries the next provider in your chain and puts the failing one on cooldown.

Pure Python 3 standard library — no `pip install`, no VPS.

## Architecture

```
Claude Code ──Anthropic format──▶ Rajesh AI Router (127.0.0.1:8787)
                                      │  model=auto → ordered fallback chain
                                      ├─▶ Provider 1 (your API key)
                                      ├─▶ Provider 2 (on error / 429)
                                      └─▶ Provider 3 (final fallback)
Other clients ──OpenAI format───▶ same endpoint
```

- Anthropic format: `POST /v1/messages` (what Claude Code uses)
- OpenAI format: `POST /v1/chat/completions` (Cline, Cursor, etc.)
- Streaming and tool calling are translated between the two formats.
- `GET /health` and `GET /v1/models` for status checks.
- A localhost-only setup wizard at `/setup` for entering keys and ordering
  the fallback chain.

## Quick start

Windows: double-click `start.bat`. It creates `.env` on first run, starts
the server, and opens the setup wizard in your browser. Add your provider
keys, order the chain, press **Done — Save & Restart**, then double-click
`claude-code.bat` to launch Claude Code through the router.

Linux/macOS:

```bash
cp .env.example .env   # fill in your provider keys
python3 server.py      # or ./start.sh
```

On first run a gateway key is auto-generated, saved to `.gateway_key`, and
printed in the terminal. To rotate it: `python3 server.py --generate-key`.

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

See `.env.example`. Key settings:

- `FALLBACK_CHAIN` — comma-separated `provider/model` list, tried in order
- `COOLDOWN_SECONDS` — how long a rate-limited provider is skipped
- One `*_API_KEY` variable per provider you use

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
