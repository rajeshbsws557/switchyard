# Changelog

## 2027-01-02 — /health detail requires the gateway key, plus uptime/in-flight (day 12/30)

- `GET /health` answered anyone with the configured providers, the
  full fallback chain and which models were cooling down. That is
  operational reconnaissance: harmless while bound to loopback, but
  if `HOST` is ever widened a remote caller can still send a
  localhost `Host` header and read the whole setup. Health/metrics
  guidance is consistent on this split — minimal public liveness,
  detail behind authentication (dev.to health-check guide;
  python-observability.com, "Securing the Metrics Endpoint").
  A Prometheus-style `/metrics` was rejected: for one developer on
  one machine it is bloat, and unlabelled counters in the detail
  view answer "is it wedged" without an inventory surface.
- Unauthenticated (or wrong-key) `/health` now returns only
  `{"status": "ok"}` with `Cache-Control: no-store` — the setup
  wizard's restart check is unaffected. With the gateway key it
  returns the previous detail plus `uptime_seconds`,
  `in_flight_requests` (including the health request itself),
  `requests_total` and `max_concurrent_handlers`. Counters are
  process-local, reset on restart, and carry no provider/model/path
  labels. Migration: scripts that read providers/chain from
  `/health` must now send the gateway key.
- 3 new tests (70 total).

## 2027-01-01 — Log lines cannot leak query strings or forge entries (day 11/30)

- The access log wrote the raw request target (`self.path`) to stderr,
  query string included — exactly where tokens end up
  (`/v1/models?api_key=...`) — with no timestamp and no status code,
  so a redirected log could neither be trusted nor tell a 401 from a
  200. Overriding `log_message` also dropped the control-character
  scrubbing CPython added to `http.server`'s default logger
  (gh-100001): a crafted request path could send terminal escape
  codes to whoever was watching the console, or forge extra lines.
  This closes the audit's log-rotation item honestly: Switchyard
  writes no log file, so there is nothing to rotate — the fix is
  making the stderr lines safe to redirect and keep.
- Every server log line now goes through one sink: ISO timestamp,
  credential redaction, control characters escaped as `\xHH`,
  500-character cap, lock-guarded so handler threads cannot
  interleave, and a broken or missing stderr (full disk, Windows
  service) is swallowed instead of breaking the request. Access
  lines are `METHOD /path STATUS` with the query string and fragment
  stripped (absolute-form targets too); fallback, error, and
  connection-closed lines use the same sink. CLI warnings from the
  Claude Code launcher and browser opener are unchanged. No config
  changes.
- 4 new tests (67 total).

## 2026-12-31 — Setup wizard opens after the server is listening (day 10/30)

- `start.bat` opened the setup URL in the browser before Python had
  even started, so the browser raced the server and often landed on
  a connection-refused page that needed a manual refresh. It also
  hardcoded port 8787, so anyone who set `PORT` in `.env` got a tab
  pointing at nothing — the same hardcoded-address bug the Claude
  Code launcher had until day 8.
- The browser now opens from `server.py --open-setup`, which
  `start.bat` passes: only after the server socket is bound and
  listening (connections queue in the backlog, so the browser cannot
  beat the server to the port), at the `HOST`/`PORT` the server
  actually bound — wildcard binds map back to loopback, IPv6
  literals are bracketed. It runs in a daemon thread because
  `webbrowser.open` can block with a text-mode browser on Unix, and
  a browser failure is a warning with the URL to open manually,
  never a dead gateway. A setup-save restart does not reopen the
  wizard. `python3 server.py --open-setup` works on Linux/macOS too;
  plain `python3 server.py` opens nothing, as before. `start.bat`
  also propagates the server exit code and only pauses for
  double-click (no-argument) runs.
- 4 new tests (63 total).

## 2026-12-30 — Loopback-only CORS for browser clients (day 9/30)

- Every `OPTIONS` request returned 405 with no CORS headers, so any
  browser client — a local chat UI or a dev server on another
  localhost port — was blocked before its first call: JSON plus an
  `Authorization` header always triggers a preflight, and the
  preflight never carries the key, so it cannot be auth-gated
  either. Claude Code and curl never noticed; browsers always did.
- Preflights on `/v1/*` and `/health` now return 204 for loopback
  origins only (`localhost`, `127.0.0.1`, `[::1]`, any port,
  http/https), echoing the exact origin (never `*`) with
  `Vary: Origin`, allowed headers `Authorization`, `Content-Type`,
  `x-api-key`, `anthropic-version`, `anthropic-beta`, and a 600s
  preflight cache. Chrome Private Network Access preflights from
  those origins get `Access-Control-Allow-Private-Network: true`.
  Actual responses (errors and streams included) carry the same
  exact-origin grant plus exposed `Retry-After` /
  `X-Switchyard-Estimated`, so a UI can read a 401/429 instead of
  a generic network failure.
- Deliberately not granted: public origins (a wildcard would let
  any website drive the gateway from a visitor's browser) and the
  `/setup` / `/admin` paths at any origin — setup's `X-Setup`
  header defence relies on cross-origin preflight failing, and
  `X-Setup` is not an allowed CORS header. Auth on real requests
  is unchanged. No config changes.
- 4 new tests (59 total).

## 2026-12-29 — Claude Code launcher reads the server's key (day 8/30)

- `claude-code.bat` read `.gateway_key` unconditionally and hardcoded
  port 8787, but the server prefers `GATEWAY_API_KEY` from `.env`
  over `.gateway_key` and honours `HOST`/`PORT` from `.env`. Anyone
  who set a key or port in `.env` launched Claude Code with a stale
  token (401) or the wrong address — or was told to run `start.bat`
  first because no `.gateway_key` existed, even with the server
  already running. The setup wizard's Open Claude Code button had
  the same bug on Windows, since it launched the batch file.
- The launcher now lives in `server.py --claude [args...]`, built
  from the server's own configuration, and `claude-code.bat` is a
  thin wrapper around it. Parsing `.env` in batch was rejected: a
  key containing `%`, `&` or `!` would be corrupted or split into
  commands. Extra arguments pass through to Claude Code, its exit
  code is propagated, a missing `claude` on PATH exits 127 with a
  clear message, and it warns when the server does not seem to be
  running. npm's Windows `claude.cmd` shim is run via `cmd /c`,
  since CreateProcess cannot execute a batch file directly.
- Provider keys are stripped from Claude Code's environment before
  launch (they share the server process's environment via `.env`,
  and Claude Code runs shell tools), as is any leftover
  `ANTHROPIC_API_KEY`. The macOS/Linux Open Claude Code paths now
  run the same launcher, so the gateway token no longer appears in
  the AppleScript text. No config changes; the double-click flow is
  unchanged.
- 3 new tests (55 total).

## 2026-12-28 — Honest provider configuration (day 7/30)

- Kilo and Ollama were reported as configured on every install,
  key or no key, enabled or not: `/health`, `/v1/models` context,
  and the startup banner claimed providers the user never set up.
  Keyless does not mean configured — Kilo's anonymous access covers
  free models only, and Ollama still has to be installed, running,
  and have the model pulled. They now count as configured only
  with a saved key, a `<PROVIDER>_BASE_URL` override, or an entry
  in `FALLBACK_CHAIN` (enabling them in `/setup` writes that
  entry). An explicit `provider/model` request still works either
  way; asking for it is the opt-in. A fresh install now honestly
  reports `providers: []` / "none yet".
- The `model=auto` 503 when nobody could be tried always blamed a
  missing API key, even when `FALLBACK_CHAIN` was empty or every
  entry was misspelled — cases no key can fix. The error now names
  the actual cause (empty chain, unknown providers with the known
  list, or genuinely no saved key, noting Kilo free models and
  local Ollama still need enabling). The setup card for Kilo now
  says "free models need no key" instead of "no key yet", and
  `.env.example`'s Ollama example gained its missing `/v1`.
- 2 new tests (52 total). No config changes; existing chains that
  already list Kilo/Ollama behave exactly as before.

## 2026-12-27 — count_tokens estimate accuracy (day 6/30)

- `/v1/messages/count_tokens` was `len(json.dumps(request)) // 4`,
  which is wrong in both directions. A base64 screenshot counted as
  text, so one image could report 100k+ tokens and trigger Claude
  Code compaction on a nearly empty context; non-ASCII text was
  charged for its `\uXXXX` JSON escapes (6 chars per character)
  instead of its real token density; and model name, `max_tokens`,
  metadata, and cache markers counted as if they were model input.
- The endpoint now walks only model-visible content — system,
  messages, tool definitions — weighting ASCII at ~4 chars/token and
  non-ASCII at 0.75 tokens/char (CJK tokenises at roughly 1.4
  chars/token), with per-turn/tool framing. Images use a fixed
  ~1,600-token reserve (vision cost follows pixel geometry, capped
  around there on standard-tier models, not encoded bytes),
  documents a rough 2,000-token reserve, and opaque payloads
  (thinking signatures, `redacted_thinking`, base64 data) are not
  counted. It is still an estimate — there is no upstream tokenizer
  in a zero-dependency gateway — and the response now says so with
  an `X-Switchyard-Estimated: true` header.
- 3 new tests (50 total). No config changes.

## 2026-12-26 — Thinking / reasoning round-trip (day 5/30)

- Upstream reasoning was silently dropped in both directions.
  Reasoning models on OpenAI-compatible APIs return their chain of
  thought beside the answer (`reasoning_content` on DeepSeek-style
  providers, `reasoning` on others); Switchyard now surfaces it to
  Anthropic-format clients as a `thinking` block — streamed as
  `thinking_delta`s ending with a `signature_delta`, or as the first
  content block in a non-streaming reply. The signature is empty:
  upstream reasoning has no Anthropic signature, so that history must
  not be replayed to the real Anthropic API.
- Assistant `thinking` blocks in the next request are sent back
  upstream as `reasoning_content`. This is not cosmetic:
  thinking-mode providers reject tool-carrying requests with HTTP 400
  unless every earlier assistant turn's reasoning is passed back in
  full, so a Claude Code tool loop against such a provider failed on
  its second request. `redacted_thinking` blocks are dropped (opaque
  Anthropic data, no upstream equivalent), and the Anthropic
  `thinking` request parameter itself is still not forwarded —
  reasoning models use their own defaults.
- 3 new tests (47 total). No config changes.

## 2026-12-25 — Stream keepalive pings (day 4/30)

- A slow upstream (e.g. a reasoning model thinking for a minute)
  sent nothing to the client after the initial Anthropic `ping`, so
  the stream looked like a dead connection and could be given up on
  and retried. Switchyard now sends an Anthropic `ping` event — or
  an SSE comment line on the OpenAI endpoint, which parsers ignore —
  after `STREAM_KEEPALIVE_SECONDS` (default 15, `0` disables) with
  nothing sent to the client. The deadline runs from the last byte
  sent to the client, not the last upstream chunk, so upstream
  deltas that are not forwarded (such as `reasoning_content`) do
  not suppress the keepalive. Upstream reading moved to a bounded-
  queue reader thread, so a slow client still back-pressures the
  upstream instead of buffering the response in memory.
- A client hangup (often first seen on a keepalive write) is no
  longer counted as an upstream failure or put on cooldown; an
  upstream connection reset still is. Stream responses now also
  send `Cache-Control: no-cache` / `X-Accel-Buffering: no` so
  intermediaries do not buffer them.
- 5 new tests (44 total). New optional config:
  `STREAM_KEEPALIVE_SECONDS`.

## 2026-12-24 — Fragmented tool-name assembly (day 3/30)

- Some OpenAI-compatible providers split a streamed tool call's
  `function.name` across chunks (`get_` then `weather`), re-send it,
  or send it cumulatively. Switchyard emitted the first fragment as
  the Anthropic `tool_use` name, handing the client a tool that does
  not exist — and Anthropic's stream has no name delta to correct it.
  The `tool_use` block start is now held until the name is complete
  (arguments starting, following text, or stream end flushes it),
  with fragments, re-sends, and cumulative forms merged into one
  name. Arguments or a tool ID arriving before the name completes
  are buffered, not dropped; a name-only call with no arguments is
  still emitted. A non-integer upstream tool `index` no longer
  risks crashing the stream translation.
- 3 new tests (39 total). No config or API changes.

## 2026-12-23 — Streamed usage fidelity (day 2/30)

- Streamed Anthropic responses now report real token usage instead of
  `input_tokens: 0` and a character-count guess. Switchyard asks
  OpenAI-compatible upstreams for the final usage chunk
  (`stream_options.include_usage`) and reports cumulative
  `input_tokens` / `output_tokens` in `message_delta`, splitting
  cached prompt tokens into `cache_read_input_tokens` (OpenAI counts
  them inside `prompt_tokens`; Anthropic excludes them from
  `input_tokens`).
- A provider that rejects `stream_options` with HTTP 400 is retried
  once without it, so usage reporting can never break a stream that
  would otherwise work; the estimate fallback remains for providers
  that send no usage.
- 3 new tests (36 total). No config changes.

## 2026-12-22 — Tool-result fidelity (day 1/30)

- Anthropic `tool_result` blocks with `is_error: true` now reach
  OpenAI-compatible upstreams with an `Error: ` prefix (the OpenAI
  tool role has no error flag; previously a failed tool looked like a
  successful one). Image blocks inside a tool result (e.g. a
  screenshot) are no longer silently dropped: they are forwarded in a
  following user message, since OpenAI tool messages are text-only.
- Image translation is shared and stricter: `url` image sources are
  forwarded (http/https only), and an unrecognised base64
  `media_type` falls back to `image/png` instead of being passed
  through into the data URL.
- 3 new tests (33 total). No config or API changes.

## 2026-12-21 — Security & reliability hardening

External audit findings P0+P1 fixed, with a stdlib `unittest` suite
(`tests/`, fake loopback upstream — no real provider calls) and CI on
Python 3.9 / 3.11 / 3.13.

Security:
- Empty/truncated `.gateway_key` no longer yields an empty gateway key
  (which authenticated requests with no `x-api-key` header); a fresh key
  is generated. Short `GATEWAY_API_KEY` values are refused at startup.
  Auth comparison is constant-time; missing auth headers are rejected.
- `Host` header is validated on every route (127.0.0.1 / localhost /
  [::1] only, else 421), closing the DNS-rebinding path to the setup
  wizard. Security headers added; the gateway key is no longer rendered
  into the setup page HTML (explicit Reveal click only).
- Model IDs are charset-validated and `.env` writes reject newline
  injection and are atomic (tmp + replace), so a crafted model ID cannot
  inject config lines or a crash cannot shred saved keys.
- Upstream error bodies are never forwarded to clients or logs (they can
  echo key prefixes); upstream 4xx maps to 502 instead of looking like
  the client's own credential failure. 429 is returned only when every
  candidate was rate-limited, with `Retry-After`.

Reliability:
- A stream that ends without a terminal finish reason / `[DONE]`, or
  dies mid-response, now emits an explicit `event: error` — never a
  fake `end_turn` / `message_stop` on a truncated answer.
- Malformed HTTP 200 upstream bodies (e.g. HTML challenge pages) are
  detected before committing and fall back to the next provider.
  Non-object bodies, non-string models, `usage: null`, and other bad
  shapes return JSON errors instead of dropping the connection.
- Circuit breaker: 401/403/404/5xx cool down with capped exponential
  backoff (previously only 429 did). `Retry-After: 0` means no cooldown
  (was 300s); HTTP-date form parsed; cooldowns capped at 900s, pruned,
  and measured on a monotonic clock. A per-request deadline
  (`REQUEST_DEADLINE_SECONDS`, default 120) bounds the whole chain.
- Setup wizard: OpenAI card added (9 providers, matching the router);
  hand-configured chain entries with no wizard card are preserved on
  save instead of silently deleted; Done verifies `/health` before
  claiming success; chain text uses `textContent`, not `innerHTML`;
  provider Test no longer mutates global env or poisons cooldowns.
- `HEAD` is routed (unknown paths 404, was blanket 200). Request bodies
  are capped at 8 MB (413), accepted sockets time out, and handler
  concurrency is bounded. Numeric config is range-validated.
- `--generate-key` / `/admin/generate-key` now refuse when
  `GATEWAY_API_KEY` in `.env` owns the key, instead of silently no-oping.
