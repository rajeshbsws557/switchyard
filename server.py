#!/usr/bin/env python3
"""
Switchyard — your own legitimate AI gateway for Claude Code.

Combines YOUR OWN provider accounts (OpenRouter, Requesty, Kilo,
Groq, Gemini, DeepSeek, Cerebras, Ollama) behind one endpoint and one
auto-generated key, with smart fallback: when one provider errors before
streaming starts, or is rate-limited (429), the next provider in the
chain is tried automatically and the failing one is put on cooldown.
If a stream dies mid-response, the client gets an explicit error
event instead of a fake successful completion.

Two API dialects are served:
  * Anthropic format  POST /v1/messages          <- Claude Code uses this
  * OpenAI format     POST /v1/chat/completions  <- Cline/Cursor/etc.

Claude Code setup:
    export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
    export ANTHROPIC_AUTH_TOKEN=<gateway key printed at startup>
    export ANTHROPIC_MODEL=auto
    export ANTHROPIC_SMALL_FAST_MODEL=auto
    claude

No website scraping, no pooled accounts, no prompt logging. Use one
account per provider, as each provider's terms require.
"""

import html
import http.client
import json
import os
import platform
import queue
import re
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(os.path.join(BASE_DIR, ".env"))

def _env_int(name, default, minimum, maximum):
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(
            f"Error: {name} must be a whole number, got {raw!r}. "
            f"Fix it in your .env file (example: {name}={default}).")
    if not minimum <= value <= maximum:
        raise SystemExit(
            f"Error: {name} must be between {minimum} and {maximum}, "
            f"got {value}. Fix it in your .env file.")
    return value


HOST = os.environ.get("HOST", "127.0.0.1")
PORT = _env_int("PORT", 8787, 1, 65535)
UPSTREAM_TIMEOUT = _env_int("UPSTREAM_TIMEOUT_SECONDS", 180, 1, 600)
COOLDOWN_SECONDS = _env_int("COOLDOWN_SECONDS", 300, 0, 900)
# Total budget across the whole fallback chain for one request, so
# N providers x UPSTREAM_TIMEOUT can never pin a thread for minutes.
REQUEST_DEADLINE_SECONDS = _env_int("REQUEST_DEADLINE_SECONDS", 120, 5, 1800)
# Send an SSE keepalive (Anthropic "ping" event / OpenAI comment line)
# after this many seconds without anything sent to the client, so a
# slow reasoning model does not look like a dead connection. The
# deadline is measured from the last byte sent to the client, not the
# last upstream chunk: upstream deltas Switchyard does not forward
# (e.g. role-only deltas) must not suppress the keepalive. 0 disables.
STREAM_KEEPALIVE_SECONDS = _env_int("STREAM_KEEPALIVE_SECONDS", 15, 0, 300)
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_CONCURRENT_HANDLERS = 32
MAX_COOLDOWN_SECONDS = 900
MIN_GATEWAY_KEY_LENGTH = 32
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"AIza[A-Za-z0-9_-]{8,}"),
    re.compile(r"gsk_[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{8,}"),
]


def redact(text):
    """Strip anything that looks like a credential from log/error text."""
    out = str(text)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[redacted]", out)
    return out


# One sink for every server log line. Switchyard writes no log file
# (stderr only, so there is nothing to rotate), but a user who
# redirects stderr to a file gets lines that are safe to keep:
# timestamped, credential-redacted, control characters escaped
# (a remote client must not be able to send terminal escape codes
# or forge extra log lines through a crafted request path -- the
# same scrubbing CPython added to http.server's default log_message
# in gh-100001, which overriding log_message would otherwise lose),
# length-capped so one huge request target cannot flood the file,
# and written under a lock so handler threads cannot interleave.
# Logging must never break a request: a closed/full stderr (or no
# stderr at all, as in a Windows service) is swallowed.
_LOG_LOCK = threading.Lock()
_LOG_MAX_CHARS = 500
_CONTROL_CHAR_TABLE = {code: "\\x%02x" % code
                       for code in list(range(32)) + list(range(127, 160))}


def log_line(message):
    text = redact(message).translate(_CONTROL_CHAR_TABLE)
    if len(text) > _LOG_MAX_CHARS:
        text = text[:_LOG_MAX_CHARS] + "...[truncated]"
    stamp = datetime.now(timezone.utc).astimezone().isoformat(
        timespec="seconds")
    try:
        with _LOG_LOCK:
            sys.stderr.write(f"{stamp} {text}\n")
            sys.stderr.flush()
    except (OSError, ValueError, AttributeError):
        pass


def safe_log_path(path):
    """Request path for a log line: path only, never the query string.

    Query strings are where tokens end up (?api_key=...), and the
    fragment has no business in a log either. Absolute-form targets
    (http://host/path?...) reduce to their path the same way.
    """
    try:
        return urllib.parse.urlparse(path or "").path or "/"
    except ValueError:
        return "/"


def valid_model_id(model):
    return isinstance(model, str) and bool(_MODEL_ID_RE.match(model))

# provider -> (default OpenAI-compatible base URL, env var holding the key)
_PROVIDER_DEFAULTS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "requesty":   ("https://router.requesty.ai/v1", "REQUESTY_API_KEY"),
    "kilo":       ("https://ai-gateway.kilo.ai/api/v1", "KILO_API_KEY"),
    "groq":       ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "gemini":     ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "deepseek":   ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "cerebras":   ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    "openai":     ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "ollama":     ("http://localhost:11434/v1", None),
}
PROVIDERS = {
    name: (os.environ.get(f"{name.upper()}_BASE_URL", base), env)
    for name, (base, env) in _PROVIDER_DEFAULTS.items()
}

# Smart-routing chain for model="auto": strongest/most generous first.
# Override in .env with FALLBACK_CHAIN=provider/model,provider/model,...
DEFAULT_CHAIN = [
    "openrouter/openrouter/free",
    "groq/openai/gpt-oss-120b",
    "deepseek/deepseek-flash",
    "cerebras/gpt-oss-120b",
]
FALLBACK_CHAIN = [m.strip() for m in
                  os.environ.get("FALLBACK_CHAIN", ",".join(DEFAULT_CHAIN)).split(",")
                  if m.strip()]

_cooldowns = {}          # "provider/model" -> monotonic time it may be retried
_failures = {}           # "provider/model" -> consecutive failure count
_cooldown_lock = threading.Lock()


def provider_key(env_var):
    return os.environ.get(env_var, "") if env_var else None


# Providers that can work without a key (a key may raise limits).
KEY_OPTIONAL = {"kilo", "ollama"}

# Setup-wizard catalogue, in recommended smart-routing order.
PROVIDER_INFO = [
    {"id": "openrouter", "name": "OpenRouter", "badge": "API key",
     "desc": "Many models behind one API key; pick a model ID from the OpenRouter catalog",
     "url": "https://openrouter.ai/keys", "model": "openrouter/free"},
    {"id": "requesty", "name": "Requesty", "badge": "API key",
     "desc": "Pick a model ID from the Requesty catalog",
     "url": "https://app.requesty.ai/api-keys", "model": ""},
    {"id": "kilo", "name": "Kilo Gateway", "badge": "Gateway",
     "desc": "Gateway aimed at coding agents; pick a model ID from the Kilo catalog",
     "url": "https://app.kilo.ai", "model": "kilo-auto/free"},
    {"id": "groq", "name": "Groq", "badge": "API key",
     "desc": "Very fast inference; good for gpt-oss and Llama models",
     "url": "https://console.groq.com/keys", "model": "openai/gpt-oss-120b"},
    {"id": "gemini", "name": "Google AI Studio (Gemini)", "badge": "API key",
     "desc": "Gemini models via Google AI Studio; check data-use terms before sending private code",
     "url": "https://aistudio.google.com/apikey", "model": "gemini-3.8-flash"},
    {"id": "deepseek", "name": "DeepSeek", "badge": "Pay as you go",
     "desc": "Low-cost pay-as-you-go; a solid final fallback",
     "url": "https://platform.deepseek.com/api_keys", "model": "deepseek-flash"},
    {"id": "cerebras", "name": "Cerebras", "badge": "Pay as you go",
     "desc": "Very fast inference, pay as you go",
     "url": "https://cloud.cerebras.ai", "model": "gpt-oss-120b"},
    {"id": "openai", "name": "OpenAI", "badge": "API key",
     "desc": "GPT models via the OpenAI API; pick a model ID from the OpenAI catalog",
     "url": "https://platform.openai.com/api-keys", "model": ""},
    {"id": "ollama", "name": "Ollama (local)", "badge": "Local · private",
     "desc": "Local models on your own machine; install Ollama and pull a model first",
     "url": "https://ollama.com/download", "model": "llama3.1"},
]


def is_configured(provider):
    """True only when the user actually opted this provider in.

    Key providers need a saved key. Kilo and Ollama can work without
    one (Kilo anonymously for free models only; Ollama locally, once
    installed, running, and the model pulled), but that does not make
    them configured on a fresh install: they count only with a saved
    key, a <PROVIDER>_BASE_URL override, or an entry in
    FALLBACK_CHAIN. Reporting them as configured unconditionally made
    /health and the startup banner claim providers the user never set
    up. An explicit provider/model request still works either way;
    asking for it is the opt-in.
    """
    if provider not in PROVIDERS:
        return False
    env = PROVIDERS[provider][1]
    if env and provider_key(env):
        return True
    if provider not in KEY_OPTIONAL:
        return False
    if os.environ.get(f"{provider.upper()}_BASE_URL"):
        return True
    return any(entry.split("/", 1)[0] == provider
               for entry in FALLBACK_CHAIN)


def empty_chain_message():
    """Why model=auto has nobody to try, naming the actual cause.

    The old message always blamed a missing API key, which sent users
    to paste keys when the real problem was an empty or misspelled
    FALLBACK_CHAIN that no key could fix.
    """
    if not FALLBACK_CHAIN:
        return ("FALLBACK_CHAIN is empty, so model=auto has no "
                "provider to try. Open http://127.0.0.1:8787/setup, "
                "enable at least one provider, and press Done.")
    unknown = [entry for entry in FALLBACK_CHAIN
               if "/" not in entry
               or entry.split("/", 1)[0] not in PROVIDERS]
    if len(unknown) == len(FALLBACK_CHAIN):
        return ("No entry in FALLBACK_CHAIN names a known provider "
                f"({redact(', '.join(unknown))[:200]}). Entries look "
                "like provider/model, e.g. deepseek/deepseek-flash; "
                "known providers: "
                + ", ".join(PROVIDERS) + ". Fix the chain in "
                "http://127.0.0.1:8787/setup or .env.")
    message = ("No provider in the routing chain has a saved API key "
               "yet. Open http://127.0.0.1:8787/setup, paste a key, "
               "and press Done (Test alone does not save the key). "
               "Kilo free models and a local Ollama need no key, but "
               "still have to be enabled there.")
    if unknown:
        message += (" Also ignored as unknown: "
                    + redact(", ".join(unknown))[:200] + ".")
    return message


def configured_providers():
    return [name for name in PROVIDERS if is_configured(name)]


def _prune_cooldowns(now):
    for model_id in [m for m, until in _cooldowns.items() if until <= now]:
        del _cooldowns[model_id]


def on_cooldown(model_id):
    now = time.monotonic()
    with _cooldown_lock:
        _prune_cooldowns(now)
        return _cooldowns.get(model_id, 0) > now


def start_cooldown(model_id, seconds=None):
    """seconds=None -> configured default; 0 -> no cooldown at all."""
    if seconds is None:
        seconds = COOLDOWN_SECONDS
    seconds = max(0, min(int(seconds), MAX_COOLDOWN_SECONDS))
    with _cooldown_lock:
        if seconds == 0:
            _cooldowns.pop(model_id, None)
        else:
            _cooldowns[model_id] = time.monotonic() + seconds


def parse_retry_after(value):
    """Retry-After header -> seconds (capped), or None if unusable.
    Handles both delta-seconds and HTTP-date forms; 0 stays 0."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return min(int(value), MAX_COOLDOWN_SECONDS)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0, min(int(delta), MAX_COOLDOWN_SECONDS))


def record_failure(model_id, status, retry_after=None):
    """Circuit-breaker: 429 honours Retry-After; auth/not-found and
    5xx back off exponentially (capped) instead of being retried at
    full latency on every request forever."""
    with _cooldown_lock:
        count = _failures.get(model_id, 0) + 1
        _failures[model_id] = count
    if status == 429:
        start_cooldown(model_id, retry_after)  # None -> default, 0 -> none
    elif status in (401, 403, 404):
        start_cooldown(model_id, min(MAX_COOLDOWN_SECONDS, 60 * 2 ** (count - 1)))
    elif status >= 500:
        start_cooldown(model_id, min(MAX_COOLDOWN_SECONDS, 30 * 2 ** (count - 1)))


def record_success(model_id):
    with _cooldown_lock:
        _failures.pop(model_id, None)
        _cooldowns.pop(model_id, None)


# --------------------------------------------------------------------------
# Gateway key: from .env, else auto-generated once and saved locally.
# --------------------------------------------------------------------------

_KEY_FILE = os.path.join(BASE_DIR, ".gateway_key")


def _write_key_file(key):
    tmp = _KEY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(key)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, _KEY_FILE)


def load_or_create_gateway_key():
    key = os.environ.get("GATEWAY_API_KEY", "").strip()
    if key:
        if len(key) < MIN_GATEWAY_KEY_LENGTH:
            raise SystemExit(
                f"Error: GATEWAY_API_KEY in .env is too short "
                f"(minimum {MIN_GATEWAY_KEY_LENGTH} characters). "
                "Set a long random value, or remove it to auto-generate one.")
        return key, False
    if os.path.exists(_KEY_FILE):
        with open(_KEY_FILE, encoding="utf-8") as fh:
            saved = fh.read().strip()
        if len(saved) >= MIN_GATEWAY_KEY_LENGTH:
            return saved, False
        # Empty/truncated key file: never run with a guessable key.
        log_line("warning: .gateway_key was empty or too short; "
                 "generating a fresh gateway key.")
    key = "switchyard-" + secrets.token_urlsafe(32)
    _write_key_file(key)
    return key, True


GATEWAY_API_KEY, _KEY_WAS_GENERATED = load_or_create_gateway_key()
_KEY_FROM_ENV = bool(os.environ.get("GATEWAY_API_KEY", "").strip())


def rotate_gateway_key():
    global GATEWAY_API_KEY
    GATEWAY_API_KEY = "switchyard-" + secrets.token_urlsafe(32)
    _write_key_file(GATEWAY_API_KEY)
    return GATEWAY_API_KEY


# --------------------------------------------------------------------------
# Upstream calling with fallback
# --------------------------------------------------------------------------

class UpstreamFailure(Exception):
    def __init__(self, model_id, status, body, retry_after=None):
        super().__init__(f"{model_id} -> {status}")
        self.model_id, self.status = model_id, status
        self.body = redact(body)[:300]
        self.retry_after = retry_after


def candidates_for(requested_model):
    """Ordered list of provider/model ids to try for this request."""
    if not isinstance(requested_model, str) or requested_model in ("auto", "") \
            or requested_model.startswith("claude"):
        chain = [m for m in FALLBACK_CHAIN if is_configured(m.split("/", 1)[0])]
        ready = [m for m in chain if not on_cooldown(m)]
        return ready or chain  # if everything is cooling down, try anyway
    return [requested_model]


def call_upstream(model_id, payload, timeout=None, key_override=None,
                  record_cooldown=True):
    """POST to one provider. Returns the open response on HTTP < 400,
    raises UpstreamFailure otherwise (so the caller can fall back)."""
    provider, upstream_model = model_id.split("/", 1)
    base_url, env_var = PROVIDERS[provider]
    key = key_override if key_override is not None else provider_key(env_var)
    if env_var and not key and provider not in KEY_OPTIONAL:
        raise UpstreamFailure(model_id, 503, f"{env_var} is not set in .env")
    body = dict(payload, model=upstream_model)
    # A real User-Agent matters: some providers sit behind Cloudflare,
    # which blocks Python's default "Python-urllib" signature with
    # HTTP 403 error 1010 even when the API key is perfectly valid.
    headers = {"Content-Type": "application/json",
               "Accept": "application/json",
               "User-Agent": "Switchyard/1.0 (OpenAI-compatible gateway)"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if provider == "openrouter":
        headers["X-Title"] = "Switchyard"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        resp = urllib.request.urlopen(
            request, timeout=UPSTREAM_TIMEOUT if timeout is None else timeout)
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = ""
        retry_after = parse_retry_after(exc.headers.get("Retry-After", "")) \
            if exc.headers else None
        if record_cooldown:
            record_failure(model_id, exc.code, retry_after)
        raise UpstreamFailure(model_id, exc.code, detail,
                              retry_after=retry_after)
    except (urllib.error.URLError, TimeoutError, socket.timeout,
            http.client.HTTPException, ssl.SSLError, OSError) as exc:
        if record_cooldown:
            record_failure(model_id, 502)
        raise UpstreamFailure(model_id, 502,
                              str(getattr(exc, "reason", exc)))
    if resp.status >= 400:
        try:
            detail = resp.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = ""
        retry_after = parse_retry_after(resp.headers.get("Retry-After", ""))
        if record_cooldown:
            record_failure(model_id, resp.status, retry_after)
        resp.close()
        raise UpstreamFailure(model_id, resp.status, detail,
                              retry_after=retry_after)
    return resp


def call_with_fallback(requested_model, payload, validate_json=False):
    """Try each candidate in order; return (model_id, response).

    With validate_json=True (non-streaming), the upstream body is read
    and parsed BEFORE committing to that provider, and the parsed dict
    is returned instead of the response — a malformed HTTP 200 (e.g. a
    Cloudflare HTML challenge) then falls back like any other error.
    A total deadline bounds the whole chain."""
    candidates = candidates_for(requested_model)
    if not candidates:
        raise UpstreamFailure(
            requested_model if isinstance(requested_model, str) else "auto",
            503,
            empty_chain_message())
    failures = []
    deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    for model_id in candidates:
        if "/" not in model_id or model_id.split("/", 1)[0] not in PROVIDERS \
                or not valid_model_id(model_id.split("/", 1)[1]):
            failures.append(UpstreamFailure(model_id, 400, "unknown provider"))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failures.append(UpstreamFailure(
                model_id, 504, "request deadline exceeded"))
            break
        try:
            try:
                resp = call_upstream(model_id, payload,
                                     timeout=min(UPSTREAM_TIMEOUT, remaining))
            except UpstreamFailure as exc:
                if exc.status != 400 or "stream_options" not in payload:
                    raise
                # Some OpenAI-compatible providers reject unknown
                # fields; usage reporting must never break a stream
                # that would otherwise work, so retry this provider
                # once without stream_options before falling back.
                retry_payload = {k: v for k, v in payload.items()
                                 if k != "stream_options"}
                resp = call_upstream(
                    model_id, retry_payload,
                    timeout=min(UPSTREAM_TIMEOUT,
                                max(0.0, deadline - time.monotonic())))
            if validate_json:
                with resp:
                    raw = resp.read()
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise UpstreamFailure(
                        model_id, 502, "upstream returned a non-JSON body")
                if not isinstance(data, dict) or \
                        not isinstance(data.get("choices"), list):
                    raise UpstreamFailure(
                        model_id, 502, "upstream returned an unexpected body")
                record_success(model_id)
                return model_id, data
            record_success(model_id)
            return model_id, resp
        except UpstreamFailure as exc:
            if exc.status == 502 and validate_json:
                record_failure(model_id, 502)
            failures.append(exc)
            # Status + provider only: upstream bodies can echo request
            # fragments or key prefixes, so they are never logged.
            log_line(f"fallback: {exc.model_id} failed ({exc.status})")
        except (http.client.HTTPException, ssl.SSLError, OSError,
                TimeoutError) as exc:
            record_failure(model_id, 502)
            failures.append(UpstreamFailure(model_id, 502, type(exc).__name__))
            log_line(f"fallback: {model_id} failed (502)")
    if failures and all(f.status == 400 for f in failures):
        raise UpstreamFailure(failures[-1].model_id, 400,
                              "Unknown provider. Use model=auto or "
                              "provider/model, e.g. deepseek/deepseek-flash.")
    if failures and all(f.status == 429 for f in failures):
        waits = [f.retry_after for f in failures if f.retry_after]
        raise UpstreamFailure(
            failures[-1].model_id, 429,
            "All providers are rate-limited. Retry shortly, or add "
            "another provider to the chain in /setup.",
            retry_after=min(waits) if waits else COOLDOWN_SECONDS)
    raise UpstreamFailure(
        failures[-1].model_id if failures else "auto", 502,
        "All providers failed: " +
        "; ".join(f"{f.model_id} ({f.status})" for f in failures) +
        ". Upstream error details are withheld; check the provider "
        "keys and model IDs in /setup.")


# --------------------------------------------------------------------------
# Anthropic <-> OpenAI translation (for Claude Code)
# --------------------------------------------------------------------------

def _text_of(blocks):
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    return "".join(b.get("text", "") for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text"
                   and isinstance(b.get("text"), str))


def _image_part(block):
    """Anthropic image block -> OpenAI image_url part, or None.

    Handles base64 and url sources; anything else is dropped rather
    than forwarded in a shape upstreams would reject."""
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    if src.get("type") == "base64" and isinstance(src.get("data"), str) \
            and src["data"]:
        media = src.get("media_type")
        if media not in ("image/jpeg", "image/png", "image/gif",
                         "image/webp"):
            media = "image/png"
        return {"type": "image_url", "image_url": {
            "url": f"data:{media};base64,{src['data']}"}}
    if src.get("type") == "url" and isinstance(src.get("url"), str) \
            and src["url"].startswith(("https://", "http://")):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    return None


def _reasoning_of(message):
    """Reasoning text from an OpenAI-style message/delta, or "".

    Reasoning models on OpenAI-compatible APIs return their chain of
    thought beside the answer: DeepSeek-style providers use
    ``reasoning_content``, others (e.g. OpenRouter) use ``reasoning``.
    """
    for field in ("reasoning_content", "reasoning"):
        value = message.get(field)
        if isinstance(value, str) and value:
            return value
    return ""


# Fixed reserves for media whose token cost follows pixel/page geometry,
# not encoded byte length. A standard-tier vision model caps an image at
# roughly 1,600 tokens (Anthropic's width*height/750 rule after its
# resize); counting the base64 payload as text instead made one
# screenshot look like 100k+ tokens and could trigger compaction on a
# nearly empty context. Documents are a rougher reserve: page count is
# not visible without decoding the file, which a counter must not do.
_IMAGE_TOKEN_ESTIMATE = 1600
_DOCUMENT_TOKEN_ESTIMATE = 2000


def _estimate_text_tokens(text):
    """Rough token estimate for one text string.

    ASCII averages about 4 characters per token on English/code.
    Non-ASCII scripts tokenise far denser (CJK is roughly 1.4
    characters per token), so each non-ASCII character is weighted
    at 0.75 tokens instead of the 1.5 the old json.dumps() escape
    (``\\uXXXX``, 6 chars / 4) accidentally charged, or the 0.25 a
    plain chars/4 would charge.
    """
    if not text:
        return 0.0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return (len(text) - non_ascii) / 4.0 + non_ascii * 0.75


def _estimate_value_tokens(value, depth=0, skip_keys=()):
    """Estimate tokens for a JSON value (tool input / schema)."""
    if depth > 20:
        return 1.0
    if isinstance(value, str):
        return _estimate_text_tokens(value)
    if isinstance(value, dict):
        return sum(_estimate_text_tokens(str(k)) +
                   _estimate_value_tokens(v, depth + 1, skip_keys) + 1.0
                   for k, v in value.items() if k not in skip_keys)
    if isinstance(value, list):
        return sum(_estimate_value_tokens(v, depth + 1, skip_keys)
                   for v in value)
    return 1.0  # numbers, booleans, null


def _estimate_block_tokens(block):
    if isinstance(block, str):
        return _estimate_text_tokens(block)
    if not isinstance(block, dict):
        return 0.0
    btype = block.get("type")
    if btype == "text":
        text = block.get("text")
        return _estimate_text_tokens(text) if isinstance(text, str) else 0.0
    if btype == "thinking":
        # Replayed reasoning is real upstream input (reasoning_content);
        # its signature is not forwarded, so it is not counted.
        text = block.get("thinking")
        return _estimate_text_tokens(text) if isinstance(text, str) else 0.0
    if btype == "redacted_thinking":
        return 0.0  # dropped in translation; never reaches upstream
    if btype == "tool_use":
        name = block.get("name")
        return 4.0 + (_estimate_text_tokens(name)
                      if isinstance(name, str) else 0.0) \
            + _estimate_value_tokens(block.get("input", {}))
    if btype == "tool_result":
        content = block.get("content")
        if isinstance(content, list):
            return 4.0 + sum(_estimate_block_tokens(b) for b in content)
        return 4.0 + _estimate_block_tokens(content)
    if btype == "image":
        return float(_IMAGE_TOKEN_ESTIMATE)
    if btype == "document":
        source = block.get("source") \
            if isinstance(block.get("source"), dict) else {}
        total = 0.0
        for field in ("title", "context"):
            if isinstance(block.get(field), str):
                total += _estimate_text_tokens(block[field])
        if source.get("type") == "text" \
                and isinstance(source.get("data"), str):
            return total + _estimate_text_tokens(source["data"])
        return total + _DOCUMENT_TOKEN_ESTIMATE
    # Unknown block: count its visible fields, but never opaque payloads
    # (base64 data, signatures, cache markers are not model input text).
    return _estimate_value_tokens(
        block, skip_keys=("data", "signature", "cache_control"))


def estimate_input_tokens(req):
    """Estimate input tokens for an Anthropic-format request.

    Switchyard has no provider tokenizer (zero-dependency, and the
    upstream model varies per fallback), so /v1/messages/count_tokens
    is an estimate by design; Claude Code uses it for /context and
    compaction timing, where being roughly right matters and being
    50x off on an image does real damage. Only model-visible content
    counts: system, messages, and tool definitions. Model name,
    max_tokens, stream flags, metadata, and cache_control markers
    are not input tokens and are ignored.
    """
    if not isinstance(req, dict):
        return 1
    total = 0.0
    system = req.get("system")
    if isinstance(system, str):
        total += _estimate_text_tokens(system) + 4.0
    elif isinstance(system, list):
        total += sum(_estimate_block_tokens(b) for b in system) + 4.0
    messages = req.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            total += 4.0  # role / turn framing
            content = msg.get("content")
            if isinstance(content, str):
                total += _estimate_text_tokens(content)
            elif isinstance(content, list):
                total += sum(_estimate_block_tokens(b) for b in content)
    tools = req.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict):
                total += 8.0 + _estimate_value_tokens(
                    tool, skip_keys=("cache_control",))
    return max(1, int(total + 0.999))


def anthropic_to_openai(req):
    messages = []
    system_text = _text_of(req.get("system"))
    if system_text:
        messages.append({"role": "system", "content": system_text})
    for msg in req.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role, content = msg.get("role"), msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        text_parts, tool_calls, tool_results, images = [], [], [], []
        thinking_parts = []
        tool_images = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {"name": block.get("name", ""),
                                 "arguments": json.dumps(block.get("input", {}))},
                })
            elif btype == "tool_result":
                # OpenAI tool messages are text-only and have no error
                # flag, so preserve Anthropic semantics explicitly:
                # is_error becomes an "Error: " prefix, and image blocks
                # (e.g. screenshots) ride in a following user message
                # instead of being silently dropped.
                content = block.get("content")
                text = _text_of(content)
                if isinstance(content, list):
                    for inner in content:
                        if isinstance(inner, dict) \
                                and inner.get("type") == "image":
                            part = _image_part(inner)
                            if part:
                                tool_images.append(part)
                if block.get("is_error") is True:
                    text = "Error: " + text if text else "Error: (no output)"
                tool_results.append({
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id", ""),
                    "content": text or "(no output)",
                })
            elif btype == "image":
                part = _image_part(block)
                if part:
                    images.append(part)
            elif btype == "thinking" and role == "assistant":
                # Reasoning round-trip: thinking-mode providers with
                # tools (e.g. DeepSeek) reject the next request with
                # HTTP 400 unless every earlier assistant turn's
                # reasoning_content is passed back in full. The
                # Anthropic signature is meaningless upstream and is
                # not forwarded; redacted_thinking is opaque Anthropic
                # data with no upstream equivalent, so it is dropped.
                if isinstance(block.get("thinking"), str):
                    thinking_parts.append(block["thinking"])
        messages.extend(tool_results)
        if tool_images:
            messages.append({"role": "user", "content": [
                {"type": "text",
                 "text": "(image returned by tool)"}] + tool_images})
        if role == "assistant":
            entry = {"role": "assistant", "content": "".join(text_parts) or None}
            if thinking_parts:
                entry["reasoning_content"] = "".join(thinking_parts)
            if tool_calls:
                entry["tool_calls"] = tool_calls
            messages.append(entry)
        elif text_parts or images:
            if images:
                parts = [{"type": "text", "text": "".join(text_parts)}] + images
                messages.append({"role": "user", "content": parts})
            else:
                messages.append({"role": "user", "content": "".join(text_parts)})

    payload = {"messages": messages, "stream": bool(req.get("stream"))}
    if payload["stream"]:
        # OpenAI-compatible upstreams only send token usage on a stream
        # when asked: one final chunk with empty choices. Without this
        # the Anthropic message_delta below can only guess. Providers
        # that reject the field get one retry without it (see
        # call_with_fallback).
        payload["stream_options"] = {"include_usage": True}
    if req.get("max_tokens"):
        payload["max_tokens"] = req["max_tokens"]
    for field in ("temperature", "top_p"):
        if req.get(field) is not None:
            payload[field] = req[field]
    if req.get("stop_sequences"):
        payload["stop"] = req["stop_sequences"]
    if req.get("tools"):
        payload["tools"] = [{
            "type": "function",
            "function": {"name": t.get("name", ""),
                         "description": t.get("description", ""),
                         "parameters": t.get("input_schema", {"type": "object", "properties": {}})},
        } for t in req["tools"] if isinstance(t, dict)]
        choice = req.get("tool_choice") if isinstance(req.get("tool_choice"), dict) else {}
        if choice.get("type") == "any":
            payload["tool_choice"] = "required"
        elif choice.get("type") == "tool":
            payload["tool_choice"] = {"type": "function",
                                      "function": {"name": choice.get("name", "")}}
        elif choice.get("type") == "none":
            payload["tool_choice"] = "none"
    return payload


_STOP_REASONS = {"stop": "end_turn", "length": "max_tokens",
                 "tool_calls": "tool_use", "content_filter": "end_turn"}


def merge_tool_name(current, fragment):
    """Merge one streamed function.name delta into the name so far.

    OpenAI sends the full name in the first delta, but some
    OpenAI-compatible providers split it across chunks ("get_" then
    "weather"), re-send the full name, or send it cumulatively
    ("get_" then "get_weather"). Anthropic fixes the name in
    content_block_start with no delta to correct it, so all three
    shapes must collapse to one complete name before that event."""
    if not fragment:
        return current
    if not current or fragment.startswith(current):
        return fragment
    if current.startswith(fragment):
        return current
    return current + fragment


def openai_to_anthropic(resp_json, model_id):
    if not isinstance(resp_json, dict):
        resp_json = {}
    choices = resp_json.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices \
        and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = []
    reasoning = _reasoning_of(message)
    if reasoning:
        # No Anthropic signature exists for upstream reasoning; an
        # empty one keeps the block shape valid for Anthropic-format
        # clients, which hand the text back on the next turn so it
        # can round-trip as reasoning_content (see anthropic_to_openai).
        content.append({"type": "thinking", "thinking": reasoning,
                        "signature": ""})
    if isinstance(message.get("content"), str) and message["content"]:
        content.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        try:
            tool_input = json.loads(fn.get("arguments") or "{}")
        except (json.JSONDecodeError, TypeError):
            tool_input = {"_raw": fn.get("arguments", "")}
        content.append({"type": "tool_use",
                        "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
                        "name": fn.get("name", ""), "input": tool_input})
    if not content:
        content = [{"type": "text", "text": ""}]
    usage = resp_json.get("usage") if isinstance(resp_json.get("usage"), dict) else {}
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message", "role": "assistant", "model": model_id,
        "content": content,
        "stop_reason": _STOP_REASONS.get(choice.get("finish_reason"), "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens", 0) or 0,
                  "output_tokens": usage.get("completion_tokens", 0) or 0},
    }


# --------------------------------------------------------------------------
# Setup wizard: save keys to .env, restart, open Claude Code
# --------------------------------------------------------------------------

def save_env(updates):
    """Update .env atomically, preserving unrelated lines and comments.
    Rejects anything that could inject extra .env lines."""
    for name, value in updates.items():
        if not _ENV_NAME_RE.match(name):
            raise ValueError(f"invalid setting name: {name!r}")
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ValueError(f"invalid value for {name}")
    env_path = os.path.join(BASE_DIR, ".env")
    lines = []
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    seen = set()
    out = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            name = stripped.split("=", 1)[0].strip()
            if name in updates:
                if name not in seen:  # drop later duplicates
                    out.append(f"{name}={updates[name]}")
                    seen.add(name)
                continue
        out.append(line)
    for name, value in updates.items():
        if name not in seen:
            out.append(f"{name}={value}")
    tmp = env_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, env_path)
    for name, value in updates.items():
        os.environ[name] = value


_restart_lock = threading.Lock()
_restarting = False


def restart_server():
    """Spawn a fresh copy of this server, then exit this one.
    Guarded so double-pressing Done cannot spawn two children."""
    global _restarting
    with _restart_lock:
        if _restarting:
            return
        _restarting = True

    def _restart():
        time.sleep(0.6)
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--restarted"],
                         cwd=BASE_DIR)
        os._exit(0)
    threading.Thread(target=_restart, daemon=True).start()


def _client_host():
    """Host a local client should dial. A wildcard bind address is not
    a dial address, so map it back to loopback."""
    return "127.0.0.1" if HOST in ("0.0.0.0", "::", "") else HOST


def setup_url():
    """Setup wizard URL for a local browser, from the server's own
    HOST/PORT. start.bat used to hardcode 127.0.0.1:8787, so anyone
    who set PORT in .env got a browser tab pointing at nothing."""
    host = _client_host()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literal needs brackets in a URL
    return f"http://{host}:{PORT}/setup"


def should_open_setup(argv):
    """`--open-setup` (passed by start.bat) opens the wizard once the
    server is listening. A setup-save restart (`--restarted`) must
    not spawn another tab on top of the one the user just used."""
    return "--open-setup" in argv and "--restarted" not in argv


def open_setup_page(opener=None):
    """Open the setup wizard in the default browser; never raise.

    Only called after GatewayServer is constructed: TCPServer binds
    and activates the socket in its constructor, so the port is
    already listening (connections queue in the backlog) and the
    browser cannot race ahead of the server into a connection-refused
    page, which is what start.bat's `start http://...` before Python
    even launched produced. main() runs this in a daemon thread
    because webbrowser.open can block until exit with a text-mode
    browser on Unix, and that must not delay serve_forever().
    A browser failure is a warning, never a dead gateway.
    """
    url = setup_url()
    try:
        if opener is None:
            import webbrowser
            opener = webbrowser.open
        opened = opener(url)
    except Exception as exc:  # any browser failure: warn, keep serving
        sys.stderr.write(
            f"warning: could not open a browser ({exc}). "
            f"Open {url} manually.\n")
        return False
    if not opened:
        sys.stderr.write(
            f"warning: no browser opened. Open {url} manually.\n")
        return False
    return True


def claude_env(base_env=None):
    """Environment for a Claude Code child process.

    Built from this process's own configuration, so the token is the
    key the server actually accepts: GATEWAY_API_KEY from .env when
    set, else .gateway_key. The old claude-code.bat read .gateway_key
    unconditionally (and hardcoded port 8787), so anyone who set a
    key or port in .env launched Claude Code with a stale token or
    the wrong address and got a 401 that blamed the key file.

    Provider keys are stripped: they live in this process's
    environment (loaded from .env), and Claude Code runs shell tools
    whose environment would otherwise expose every provider key.
    ANTHROPIC_API_KEY is removed too, so a leftover Anthropic key
    cannot take precedence over the gateway token.
    """
    env = dict(os.environ if base_env is None else base_env)
    for _base, key_var in _PROVIDER_DEFAULTS.values():
        if key_var:
            env.pop(key_var, None)
    env.pop("GATEWAY_API_KEY", None)
    env.pop("ANTHROPIC_API_KEY", None)
    env.update(
        ANTHROPIC_BASE_URL=f"http://{_client_host()}:{PORT}",
        ANTHROPIC_AUTH_TOKEN=GATEWAY_API_KEY,
        ANTHROPIC_MODEL="auto",
        ANTHROPIC_SMALL_FAST_MODEL="auto",
        ANTHROPIC_CUSTOM_MODEL_OPTION="auto",
        ANTHROPIC_CUSTOM_MODEL_OPTION_NAME="Smart routing (auto)",
        ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION=(
            "Switchyard fallback chain"))
    return env


def _server_reachable(host, port, timeout=0.3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def launch_claude_code(args, runner=None, which=None, check_server=True):
    """`server.py --claude [args...]`: launch Claude Code wired to
    this gateway, passing extra arguments through. Returns the child
    exit code (127 when Claude Code cannot be launched at all).

    This is the one launcher every entry point shares — claude-code.bat
    delegates here instead of parsing .env in batch, where a key
    containing %, & or ! would be corrupted or split into commands.
    """
    runner = runner or subprocess.run
    which = which or shutil.which
    exe = which("claude")
    if not exe:
        sys.stderr.write(
            "Error: 'claude' was not found on PATH. Install Claude "
            "Code, make sure `claude --version` works in a terminal, "
            "then run this again.\n")
        return 127
    if check_server and not _server_reachable(_client_host(), PORT):
        sys.stderr.write(
            f"warning: Switchyard does not seem to be running at "
            f"http://{_client_host()}:{PORT} — start it first "
            "(start.bat on Windows, python3 server.py elsewhere). "
            "Launching Claude Code anyway.\n")
    cmd = [exe, *args]
    if exe.lower().endswith((".bat", ".cmd")):
        # npm installs Claude Code as a .cmd shim on Windows, and
        # CreateProcess cannot execute a batch file directly.
        cmd = [os.environ.get("COMSPEC", "cmd"), "/c", exe, *args]
    try:
        return runner(cmd, env=claude_env()).returncode
    except OSError as exc:
        sys.stderr.write(f"Error: could not launch Claude Code ({exc}).\n")
        return 127


def open_claude_code():
    """Open Claude Code in a new terminal, wired to this router."""
    env = claude_env()
    system = platform.system()
    try:
        if system == "Windows":
            bat = os.path.join(BASE_DIR, "claude-code.bat")
            subprocess.Popen(["cmd", "/c", "start", "cmd", "/k", bat],
                             cwd=BASE_DIR, env=env)
        elif system == "Darwin":
            # Run the shared launcher in Terminal. The gateway token
            # never enters the AppleScript text (where it would sit in
            # the osascript argument list); --claude reads the same
            # .env/.gateway_key the server does.
            shell_cmd = (
                f"cd {shlex.quote(BASE_DIR)} && "
                f"{shlex.quote(sys.executable or 'python3')} "
                "server.py --claude")
            script = ('tell application "Terminal" to do script "'
                      + shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
                      + '"')
            subprocess.Popen(["osascript", "-e", script], env=env)
        else:
            for term in (["gnome-terminal", "--"], ["konsole", "-e"],
                         ["xterm", "-e"]):
                try:
                    subprocess.Popen(
                        term + [sys.executable or "python3",
                                os.path.abspath(__file__), "--claude"],
                        env=env)
                    break
                except FileNotFoundError:
                    continue
            else:
                return False, ("No terminal found. Run "
                               "`python3 server.py --claude` manually.")
    except OSError as exc:
        return False, str(exc)
    return True, "Claude Code opening in a new terminal window."


def setup_html():
    chain_models = {}
    for entry in FALLBACK_CHAIN:
        if "/" in entry:
            provider, model = entry.split("/", 1)
            chain_models[provider] = model
    cards = []
    for info in PROVIDER_INFO:
        pid = info["id"]
        env_var = PROVIDERS[pid][1]
        has_key = bool(env_var and provider_key(env_var))
        enabled = pid in chain_models
        model = chain_models.get(pid, info["model"])
        status = ('<span class="ok">key saved</span>' if has_key else
                  '<span class="ok">free models need no key</span>'
                  if pid == "kilo" else
                  '<span class="muted">no key yet</span>' if env_var else
                  '<span class="ok">no key needed</span>')
        key_field = ""
        if env_var:
            placeholder = "Leave blank to keep the saved key" if has_key else "Paste your API key"
            key_field = (f'<input type="password" class="key" autocomplete="off" '
                         f'placeholder="{placeholder}">')
        cards.append(f"""
        <section class="card" data-provider="{pid}">
          <div class="row">
            <label class="title"><input type="checkbox" class="enabled"
              {'checked' if enabled else ''}> {html.escape(info['name'])}
              <span class="badge">{html.escape(info['badge'])}</span></label>
            <span class="order">
              <button type="button" onclick="move(this,-1)" title="Move up" aria-label="Move provider up">↑</button>
              <button type="button" onclick="move(this,1)" title="Move down" aria-label="Move provider down">↓</button>
            </span>
          </div>
          <p>{html.escape(info['desc'])} · {status}</p>
          <div class="row">
            <a class="btn" href="{info['url']}" target="_blank" rel="noopener">
              Get an API key ↗</a>
            <button type="button" onclick="testProvider(this)">Test</button>
            <span class="result"></span>
          </div>
          {key_field}
          <input type="text" class="model" value="{html.escape(model)}"
                 placeholder="model ID (from the provider catalog)">
        </section>""")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Switchyard — Setup</title>
<style>
 body{{font-family:system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px 120px;
      background:#0f1115;color:#e8eaf0}}
 h1{{font-size:26px}} .muted{{color:#9aa3b2}} .ok{{color:#4ade80}}
 .card{{background:#171b23;border:1px solid #262c38;border-radius:14px;padding:16px;margin:14px 0}}
 .row{{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}}
 .title{{font-weight:700;font-size:18px}} .badge{{background:#24304a;color:#9ec1ff;
   font-size:12px;padding:2px 8px;border-radius:99px;margin-left:6px}}
 input[type=password],input[type=text]{{width:100%;box-sizing:border-box;margin-top:10px;
   padding:11px;border-radius:9px;border:1px solid #333c4d;background:#0f1115;color:#e8eaf0}}
 button,.btn{{background:#24304a;color:#e8eaf0;border:1px solid #35425c;border-radius:9px;
   padding:9px 14px;cursor:pointer;text-decoration:none;font-size:14px}}
 button:hover,.btn:hover{{background:#2d3c5c}}
 .order button{{padding:4px 10px}}
 #donebar{{position:fixed;left:0;right:0;bottom:0;background:#11151d;border-top:1px solid #262c38;
   padding:14px;text-align:center}}
 #done{{background:#2563eb;border-color:#2563eb;font-size:18px;font-weight:700;padding:14px 42px}}
 #claude{{background:#16a34a;border-color:#16a34a;font-size:16px;font-weight:700;padding:12px 26px}}
 #msg{{margin:12px 0;min-height:22px}}
 code{{background:#1d232f;padding:2px 6px;border-radius:6px;word-break:break-all}}
</style></head><body>
<h1>Switchyard — Setup</h1>
<p>For each provider you want to use, click <b>Get an API key</b>, create an account on that provider's site, then paste your key here. Use the arrows to set the order — the top provider is tried first, and if it errors or is rate-limited (429) the router automatically falls back to the next one. Untick anything you do not want. Press <b>Done</b> to save and restart the server.</p>
<p class="muted">Gateway key (for Claude Code):
<code id="gwkey">••••••••••••••••</code>
<button type="button" onclick="revealKey()">Reveal</button>
<button type="button" onclick="copyKey()">Copy</button></p>
<div id="cards">{''.join(cards)}</div>
<div id="msg" role="status" aria-live="polite"></div>
<div id="donebar">
  <button id="done" onclick="done()">✓ Done — Save &amp; Restart</button>
  <button id="claude" onclick="openClaude()" style="display:none">Open Claude Code</button>
</div>
<script>
function move(btn, dir) {{
  const card = btn.closest('.card');
  const sib = dir < 0 ? card.previousElementSibling : card.nextElementSibling;
  if (!sib) return;
  if (dir < 0) card.parentNode.insertBefore(card, sib);
  else card.parentNode.insertBefore(sib, card);
}}
document.querySelectorAll('.key').forEach(k => k.addEventListener('input', () => {{
  if (k.value.trim()) k.closest('.card').querySelector('.enabled').checked = true;
}}));
function collect() {{
  return [...document.querySelectorAll('.card')].map(card => ({{
    provider: card.dataset.provider,
    enabled: card.querySelector('.enabled').checked,
    key: (card.querySelector('.key') || {{value:''}}).value.trim(),
    model: card.querySelector('.model').value.trim(),
  }}));
}}
async function post(path, body) {{
  const r = await fetch(path, {{method:'POST',
    headers:{{'Content-Type':'application/json','X-Setup':'1'}},
    body: JSON.stringify(body)}});
  return [r.status, await r.json().catch(() => ({{}}))];
}}
let revealedKey = '';
async function fetchKey() {{
  if (revealedKey) return revealedKey;
  const [status, data] = await post('/setup/reveal-key', {{}});
  if (data.ok) {{ revealedKey = data.gateway_api_key; }}
  return revealedKey;
}}
async function revealKey() {{
  const key = await fetchKey();
  document.getElementById('gwkey').textContent = key || 'could not load key';
}}
async function copyKey() {{
  const key = await fetchKey();
  if (key) navigator.clipboard.writeText(key);
}}
async function testProvider(btn) {{
  const card = btn.closest('.card');
  const out = card.querySelector('.result');
  out.textContent = 'testing…';
  const item = collect().find(i => i.provider === card.dataset.provider);
  const [status, data] = await post('/setup/test', item);
  out.textContent = data.ok ? '✓ Working' : '✗ ' + (data.error || status);
  out.style.color = data.ok ? '#4ade80' : '#f87171';
}}
async function done() {{
  const msg = document.getElementById('msg');
  const items = collect();
  const bad = items.filter(i => i.enabled && !i.model);
  if (bad.length) {{ msg.textContent = 'Enter a model ID for: ' + bad.map(i=>i.provider).join(', '); return; }}
  if (!items.some(i => i.enabled)) {{ msg.textContent = 'Enable at least one provider.'; return; }}
  msg.textContent = 'Saving… restarting server…';
  document.getElementById('done').disabled = true;
  const [status, data] = await post('/setup/save', {{providers: items}});
  if (!data.ok) {{
    msg.textContent = '✗ ' + (data.error || status);
    document.getElementById('done').disabled = false;
    return;
  }}
  let healthy = false;
  for (let i = 0; i < 30; i++) {{
    await new Promise(r => setTimeout(r, 700));
    try {{ const h = await fetch('/health'); if (h.ok) {{ healthy = true; break; }} }} catch (e) {{}}
  }}
  if (!healthy) {{
    msg.textContent = '✗ Saved, but the server did not come back. ' +
      'Check the server window / restart it manually, then reload this page.';
    document.getElementById('done').disabled = false;
    return;
  }}
  msg.textContent = '✓ Done! Smart routing is on: ' + data.chain.join(' → ');
  document.getElementById('claude').style.display = 'inline-block';
  window.scrollTo(0, document.body.scrollHeight);
}}
async function openClaude() {{
  const [status, data] = await post('/setup/open-claude', {{}});
  document.getElementById('msg').textContent = data.ok
    ? '✓ Opening Claude Code — check the new terminal window.'
    : '✗ ' + (data.error || status) + ' — or double-click claude-code.bat.';
}}
</script></body></html>"""


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class BodyTooLarge(Exception):
    pass


_STREAM_EOF = object()


class _KeepaliveReader:
    """Read an upstream stream in a daemon thread so the handler can
    send SSE keepalives while the upstream is silent.

    A blocking readline()/read() on the handler thread cannot do
    both, and shrinking the upstream socket timeout instead would
    raise mid-line inside http.client's buffered/chunked reader,
    where resuming is not safe. The queue is bounded, so a slow
    client still back-pressures the upstream instead of buffering
    the whole response in memory. Reader exceptions are re-raised
    on the handler thread by get(); EOF raises StopIteration.
    close() stops the reader at the next queue put; a reader blocked
    inside read_next() itself ends when the caller closes the
    upstream response (or its socket times out)."""

    def __init__(self, read_next):
        self._queue = queue.Queue(maxsize=64)
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(read_next,), daemon=True,
            name="switchyard-stream-reader")
        self._thread.start()

    def _put(self, item):
        while not self._stopped.is_set():
            try:
                self._queue.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _run(self, read_next):
        try:
            while not self._stopped.is_set():
                item = read_next()
                if not item:  # b"" from readline()/read() means EOF
                    self._put(_STREAM_EOF)
                    return
                if not self._put(item):
                    return
        except BaseException as exc:  # re-raised by get() on handler
            self._put(exc)

    def get(self, timeout):
        """Next item; raises queue.Empty on timeout, StopIteration
        at EOF, or the reader's exception."""
        item = self._queue.get(timeout=timeout)
        if item is _STREAM_EOF:
            raise StopIteration
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self._stopped.set()


_handler_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_HANDLERS)

# Process-local counters for the authenticated /health detail view.
# Deliberately not persisted and not labelled by provider/model/path:
# a metrics surface must not become an inventory of the user's setup,
# and one developer on one machine needs "is it wedged, how long has
# it been up", not a time-series database.
_PROCESS_STARTED_AT = time.monotonic()
_metrics_lock = threading.Lock()
_in_flight_requests = 0
_requests_total = 0


def _metrics_snapshot():
    with _metrics_lock:
        return {
            "uptime_seconds": max(
                0, int(time.monotonic() - _PROCESS_STARTED_AT)),
            "in_flight_requests": _in_flight_requests,
            "requests_total": _requests_total,
            "max_concurrent_handlers": MAX_CONCURRENT_HANDLERS,
        }

_SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'none'; script-src 'unsafe-inline'; "
     "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
     "base-uri 'none'; frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15  # seconds; bounds slow-loris reads on accepted sockets

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15)
        except OSError:
            pass
        self._head_only = False
        self._response_started = False
        self._log_status = "-"

    def handle(self):
        if not _handler_semaphore.acquire(blocking=False):
            try:
                body = b'{"error":{"message":"Too many concurrent requests.",' \
                       b'"type":"gateway_error"}}'
                self.wfile.write(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Retry-After: 5\r\n"
                    b"Content-Length: " + str(len(body)).encode() +
                    b"\r\nConnection: close\r\n\r\n" + body)
                self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True
            return
        try:
            super().handle()
        finally:
            _handler_semaphore.release()

    def log_message(self, fmt, *args):
        # Never log prompts, keys, or the query string: method, path
        # only, and the status send_response recorded. The base
        # class format/args carry the raw request line, so they are
        # deliberately ignored.
        log_line(f"{getattr(self, 'command', None) or '-'} "
                 f"{safe_log_path(getattr(self, 'path', ''))} "
                 f"{getattr(self, '_log_status', '-')}")

    def send_response(self, code, message=None):
        # Recorded before super() because send_response -> log_request
        # -> log_message runs inside it.
        self._log_status = code
        super().send_response(code, message)
        self._response_started = True
        for name, value in _SECURITY_HEADERS:
            self.send_header(name, value)
        origin = self._cors_origin()
        if origin:
            # Exact-origin echo (never "*") so a local browser UI can
            # read the response, errors included. _cors_origin only
            # accepts loopback origins on API paths, so /setup and
            # /admin never become cross-origin readable.
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers",
                             "Retry-After, X-Switchyard-Estimated")
            self.send_header("Vary", "Origin")

    def _cors_origin(self):
        """Loopback Origin for an API path, else None.

        Browser clients (a local chat UI, a dev server on another
        port) are cross-origin to Switchyard even on the same
        machine, and JSON + Authorization always triggers a CORS
        preflight. Public origins get nothing: a wildcard here
        would let any website drive the gateway from the visitor's
        browser, and /setup must stay unreachable cross-origin
        (its X-Setup header defence relies on preflight failing).
        """
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path != "/health" and not path.startswith("/v1/"):
            return None
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or origin == "null":
            return None
        try:
            parsed = urllib.parse.urlparse(origin)
            port = parsed.port  # raises on a malformed port
        except ValueError:
            return None
        if (parsed.scheme not in ("http", "https")
                or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or parsed.username or parsed.password
                or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            return None
        return origin

    # -- dispatch: Host validation + never drop a connection silently ----
    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("[::1]"):
            rest = host[len("[::1]"):]
            return rest == "" or (rest.startswith(":") and rest[1:].isdigit())
        name, sep, port = host.rpartition(":")
        if sep and port.isdigit():
            host = name
        elif sep:
            return False
        return host in ("127.0.0.1", "localhost")

    def _dispatch(self, fn):
        global _in_flight_requests, _requests_total
        self._response_started = False
        with _metrics_lock:
            _in_flight_requests += 1
            _requests_total += 1
        try:
            if not self._host_ok():
                # DNS-rebinding defence: a rebound evil.example page is
                # same-origin to 127.0.0.1 but still sends its own Host.
                return self.error_json(
                    421, "Misdirected request: use http://127.0.0.1 "
                         "or http://localhost.")
            fn()
        except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError):
            self.close_connection = True
        except (TimeoutError, socket.timeout):
            self.close_connection = True
            if not self._response_started:
                try:
                    self.error_json(408, "Request timed out.")
                except OSError:
                    pass
        except Exception as exc:  # always answer with JSON, never hang up
            log_line(f"error: {self.command} "
                     f"{safe_log_path(self.path)} {type(exc).__name__}")
            self.close_connection = True
            if not self._response_started:
                try:
                    self.error_json(500, "Internal gateway error.")
                except OSError:
                    pass
        finally:
            with _metrics_lock:
                _in_flight_requests -= 1

    def do_GET(self):
        self._dispatch(self._do_GET)

    def do_POST(self):
        self._dispatch(self._do_POST)

    def do_HEAD(self):
        self._head_only = True
        self._dispatch(self._do_GET)

    def _method_not_allowed(self):
        self.error_json(405, "Method not allowed.")

    def do_PUT(self):
        self._dispatch(self._method_not_allowed)

    def do_DELETE(self):
        self._dispatch(self._method_not_allowed)

    def do_PATCH(self):
        self._dispatch(self._method_not_allowed)

    def do_OPTIONS(self):
        self._dispatch(self._do_OPTIONS)

    def _do_OPTIONS(self):
        # CORS preflight: browsers send it without the Authorization
        # header, so it must be answered before (and without) auth,
        # while the real request still requires the gateway key.
        # Non-loopback origins and non-API paths keep the old 405,
        # with no Access-Control-Allow-Origin for the browser to
        # accept. X-Setup is deliberately not an allowed header.
        if not self._cors_origin():
            return self._method_not_allowed()
        requested = (self.headers.get(
            "Access-Control-Request-Method") or "").strip().upper()
        if requested and requested not in ("GET", "POST", "HEAD"):
            return self._method_not_allowed()
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, Content-Type, x-api-key, "
                         "anthropic-version, anthropic-beta")
        self.send_header("Access-Control-Max-Age", "600")
        if (self.headers.get("Access-Control-Request-Private-Network")
                or "").strip().lower() == "true":
            # Chrome Private Network Access: only ever granted to
            # the loopback origins _cors_origin already accepted.
            self.send_header("Access-Control-Allow-Private-Network",
                             "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- helpers -----------------------------------------------------------
    def send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, str(value))
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)

    def error_json(self, status, message, anthropic=False, extra_headers=None):
        if anthropic:
            self.send_json(status, {"type": "error", "error": {
                "type": "api_error", "message": message}},
                extra_headers=extra_headers)
        else:
            self.send_json(status, {"error": {"message": message,
                                               "type": "gateway_error"}},
                           extra_headers=extra_headers)

    def _failure_response(self, exc, anthropic=False):
        # Upstream 4xx (dead key, missing model) must not look like the
        # client's own credential failure: map to 502. 429 only when
        # every candidate was rate-limited (decided in call_with_fallback).
        status = exc.status if exc.status in (400, 429, 503) else 502
        headers = {}
        if status == 429:
            headers["Retry-After"] = exc.retry_after or COOLDOWN_SECONDS
        self.error_json(status, redact(exc.body), anthropic=anthropic,
                        extra_headers=headers)

    def authorised(self):
        auth = self.headers.get("Authorization")
        api_key = self.headers.get("x-api-key")
        if auth is None and api_key is None:
            return False
        if auth is not None and secrets.compare_digest(
                auth, f"Bearer {GATEWAY_API_KEY}"):
            return True
        return api_key is not None and secrets.compare_digest(
            api_key, GATEWAY_API_KEY)

    def read_json_body(self):
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            raise ValueError("chunked request bodies are not supported")
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise BodyTooLarge()
        return json.loads(self.rfile.read(length) or b"{}")

    def _read_req(self, anthropic=False):
        """Parsed JSON object body, or None after sending an error."""
        try:
            req = self.read_json_body()
        except BodyTooLarge:
            self.close_connection = True
            self.error_json(413, "Request body too large.",
                            anthropic=anthropic)
            return None
        except (ValueError, json.JSONDecodeError):
            self.error_json(400, "Request body must be valid JSON.",
                            anthropic=anthropic)
            return None
        if not isinstance(req, dict):
            self.error_json(400, "Request body must be a JSON object.",
                            anthropic=anthropic)
            return None
        if "model" in req and not isinstance(req["model"], str):
            self.error_json(400, "model must be a string.",
                            anthropic=anthropic)
            return None
        if "messages" in req and not isinstance(req["messages"], list):
            self.error_json(400, "messages must be a list.",
                            anthropic=anthropic)
            return None
        return req

    # -- GET ---------------------------------------------------------------
    def _do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            # Liveness for anyone (setup wizard, monitors): status
            # only. The detail view names the configured providers,
            # the fallback chain and which models are cooling down --
            # operational reconnaissance that must not be handed to
            # an unauthenticated caller, especially if HOST is ever
            # widened beyond loopback (a remote caller can still send
            # a localhost Host header). Send the gateway key for it.
            if not self.authorised():
                return self.send_json(
                    200, {"status": "ok"},
                    extra_headers={"Cache-Control": "no-store"})
            now = time.monotonic()
            with _cooldown_lock:
                _prune_cooldowns(now)
                cooling = {m: max(0, int(until - now))
                           for m, until in _cooldowns.items() if until > now}
            detail = {"status": "ok",
                      "providers": configured_providers(),
                      "fallback_chain": FALLBACK_CHAIN,
                      "cooling_down_seconds": cooling}
            detail.update(_metrics_snapshot())
            self.send_json(200, detail,
                           extra_headers={"Cache-Control": "no-store"})
        elif path == "/v1/models":
            if not self.authorised():
                return self.error_json(401, "Invalid or missing gateway API key.")
            models = ["auto"] + [m for m in FALLBACK_CHAIN
                                 if is_configured(m.split("/", 1)[0])]
            # Anthropic format: Claude Code's gateway model discovery
            # reads this list and rejects models it cannot find here.
            self.send_json(200, {
                "data": [{"id": m, "type": "model",
                          "display_name": "Smart routing (auto)" if m == "auto" else m,
                          "created_at": "2026-01-01T00:00:00Z"}
                         for m in models],
                "has_more": False,
                "first_id": models[0], "last_id": models[-1]})
        elif path in ("/", "/setup"):
            if not self._is_loopback():
                return self.error_json(403, "Setup is only available from this computer.")
            body = setup_html().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not self._head_only:
                self.wfile.write(body)
        else:
            self.error_json(404, "Not found.")

    def _is_loopback(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    # -- POST --------------------------------------------------------------
    def _do_POST(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        if path.startswith("/setup/"):
            return self._setup_post(path)
        if not self.authorised():
            return self.error_json(401, "Invalid or missing gateway API key.",
                                   anthropic=path.startswith("/v1/messages"))
        req = self._read_req(anthropic=path.startswith("/v1/messages"))
        if req is None:
            return
        if path == "/admin/generate-key":
            if _KEY_FROM_ENV:
                return self.error_json(
                    409, "GATEWAY_API_KEY is set in .env and takes "
                         "precedence; edit .env and restart to rotate.")
            self.send_json(200, {"gateway_api_key": rotate_gateway_key(),
                                 "note": "Old key no longer works. Update Claude Code."})
        elif path == "/v1/messages/count_tokens":
            # Estimate only (no upstream tokenizer); say so in a header
            # rather than dressing the number up as a native count.
            self.send_json(200, {"input_tokens": estimate_input_tokens(req)},
                           extra_headers={"X-Switchyard-Estimated": "true"})
        elif path == "/v1/messages":
            self._anthropic_messages(req)
        elif path == "/v1/chat/completions":
            self._openai_chat(req)
        else:
            self.error_json(404, "Not found. Use /v1/messages or /v1/chat/completions.")

    def _setup_post(self, path):
        # Local-only, Host-validated in _dispatch, and require our custom
        # header so random websites cannot POST here from the browser.
        if not self._is_loopback() or self.headers.get("X-Setup") != "1":
            return self.error_json(403, "Setup is only available from this computer.")
        req = self._read_req()
        if req is None:
            return

        if path == "/setup/reveal-key":
            self.send_json(200, {"ok": True,
                                 "gateway_api_key": GATEWAY_API_KEY})
            return

        if path == "/setup/test":
            provider = req.get("provider", "")
            model = (req.get("model") or "").strip() \
                if isinstance(req.get("model"), str) else ""
            if provider not in PROVIDERS or not valid_model_id(model):
                return self.send_json(200, {"ok": False,
                                            "error": "valid model ID required"})
            env_var = PROVIDERS[provider][1]
            test_key = req.get("key").strip() \
                if isinstance(req.get("key"), str) and req.get("key").strip() else None
            try:
                resp = call_upstream(f"{provider}/{model}", {
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1, "stream": False},
                    key_override=test_key, record_cooldown=False)
                resp.read()
                resp.close()
                self.send_json(200, {"ok": True})
            except UpstreamFailure as exc:
                self.send_json(200, {"ok": False,
                                     "error": f"provider returned {exc.status}"})
            return

        if path == "/setup/save":
            global FALLBACK_CHAIN
            items = req.get("providers")
            if not isinstance(items, list):
                return self.send_json(200, {"ok": False,
                                            "error": "providers list required"})
            updates, chain = {}, []
            for item in items:
                if not isinstance(item, dict):
                    continue
                provider = item.get("provider", "")
                if provider not in PROVIDERS:
                    continue
                env_var = PROVIDERS[provider][1]
                key = item.get("key").strip() \
                    if isinstance(item.get("key"), str) else ""
                if env_var and key:
                    updates[env_var] = key
                if item.get("enabled"):
                    model = item.get("model").strip() \
                        if isinstance(item.get("model"), str) else ""
                    if not valid_model_id(model):
                        return self.send_json(200, {
                            "ok": False,
                            "error": f"invalid model ID for {provider}"})
                    chain.append(f"{provider}/{model}")
            # Preserve hand-configured entries whose provider has no
            # wizard card, instead of silently deleting them.
            card_ids = {info["id"] for info in PROVIDER_INFO}
            for entry in FALLBACK_CHAIN:
                if "/" in entry and entry.split("/", 1)[0] not in card_ids \
                        and entry not in chain:
                    chain.append(entry)
            if not chain:
                return self.send_json(200, {"ok": False,
                                            "error": "enable at least one provider"})
            updates["FALLBACK_CHAIN"] = ",".join(chain)
            try:
                save_env(updates)
            except ValueError as exc:
                return self.send_json(200, {"ok": False, "error": str(exc)})
            FALLBACK_CHAIN = chain
            self.send_json(200, {"ok": True, "chain": chain,
                                 "note": "Saved. Server restarting."})
            restart_server()
            return

        if path == "/setup/open-claude":
            ok, message = open_claude_code()
            self.send_json(200, {"ok": ok, "error": None if ok else message,
                                 "message": message})
            return

        self.error_json(404, "Not found.")

    def _write_chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def _openai_chat(self, req):
        if not req.get("stream"):
            try:
                _model_id, data = call_with_fallback(
                    req.get("model", "auto"), req, validate_json=True)
            except UpstreamFailure as exc:
                return self._failure_response(exc)
            return self.send_json(200, data)
        try:
            _model_id, resp = call_with_fallback(req.get("model", "auto"), req)
        except UpstreamFailure as exc:
            return self._failure_response(exc)
        with resp:
            content_type = resp.headers.get("Content-Type",
                                            "application/json")
            self.send_response(resp.status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            saw_done = False
            stream_error = False
            client_gone = False
            # SSE comment keepalives are only safe on an event stream;
            # never inject them into a non-SSE body.
            keepalive = STREAM_KEEPALIVE_SECONDS \
                if "text/event-stream" in content_type else 0
            last_sent = time.monotonic()

            def write(data):
                nonlocal last_sent
                self._write_chunk(data)
                last_sent = time.monotonic()

            reader = _KeepaliveReader(lambda: resp.read(8192))
            try:
                while True:
                    timeout = None
                    if keepalive:
                        timeout = max(
                            0.0, keepalive - (time.monotonic() - last_sent))
                    try:
                        chunk = reader.get(timeout)
                    except queue.Empty:
                        # Colon-prefixed SSE comment: parsers ignore
                        # it, but the bytes reset idle timers.
                        write(b": keepalive\n\n")
                        continue
                    except StopIteration:
                        break
                    except (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError):
                        stream_error = True
                        break
                    if b"[DONE]" in chunk:
                        saw_done = True
                    write(chunk)
            except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError):
                # Client hung up; not an upstream failure, and there
                # is nobody left to send a terminal chunk to.
                client_gone = True
            except (http.client.HTTPException, ssl.SSLError, OSError,
                    TimeoutError):
                stream_error = True
            finally:
                reader.close()
            if client_gone:
                return
            if stream_error or not saw_done:
                error = {"error": {"message": "upstream stream ended "
                                              "prematurely",
                                   "type": "api_error"}}
                self._write_chunk(
                    f"data: {json.dumps(error)}\n\n".encode())
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _anthropic_messages(self, req):
        payload = anthropic_to_openai(req)
        if req.get("stream"):
            try:
                model_id, resp = call_with_fallback(
                    req.get("model", "auto"), payload)
            except UpstreamFailure as exc:
                return self._failure_response(exc, anthropic=True)
            with resp:
                self._stream_anthropic(resp, model_id)
        else:
            try:
                model_id, data = call_with_fallback(
                    req.get("model", "auto"), payload, validate_json=True)
            except UpstreamFailure as exc:
                return self._failure_response(exc, anthropic=True)
            self.send_json(200, openai_to_anthropic(data, model_id))

    def _stream_anthropic(self, resp, model_id):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        last_sent = time.monotonic()

        def send(event, data):
            nonlocal last_sent
            chunk = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
            self._write_chunk(chunk)
            last_sent = time.monotonic()

        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        send("message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model_id,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        send("ping", {"type": "ping"})

        block_index = -1
        open_block = None          # "text" or tool-call key
        tool_blocks = {}           # upstream tool index -> block index
        # Tool calls whose content_block_start is held back until the
        # name is complete (see merge_tool_name): emitting the first
        # name fragment would hand the client a tool that does not
        # exist, with no way to correct it later in the stream.
        pending_tools = {}         # upstream index -> {id, name, args}
        finish_reason = None
        saw_done = False
        stream_error = False
        output_chars = 0
        usage_tokens = None
        prompt_tokens = None
        cached_tokens = None

        def close_block():
            nonlocal open_block
            if open_block is not None:
                if open_block == "thinking":
                    # Anthropic streams end a thinking block with one
                    # signature_delta before the stop; upstream
                    # reasoning has no signature, so it is empty.
                    send("content_block_delta",
                         {"type": "content_block_delta",
                          "index": block_index,
                          "delta": {"type": "signature_delta",
                                    "signature": ""}})
                send("content_block_stop",
                     {"type": "content_block_stop", "index": block_index})
                open_block = None

        def flush_tool(idx):
            """Emit a held-back tool_use block start plus any arguments
            buffered while its name was still arriving."""
            nonlocal block_index, open_block, output_chars
            pending = pending_tools.pop(idx, None)
            if pending is None:
                return
            close_block()
            block_index += 1
            tool_blocks[idx] = block_index
            open_block = f"tool:{idx}"
            send("content_block_start", {"type": "content_block_start",
                 "index": block_index,
                 "content_block": {"type": "tool_use",
                                   "id": pending["id"]
                                   or f"toolu_{uuid.uuid4().hex[:12]}",
                                   "name": pending["name"], "input": {}}})
            if pending["args"]:
                output_chars += len(pending["args"])
                send("content_block_delta", {"type": "content_block_delta",
                     "index": block_index,
                     "delta": {"type": "input_json_delta",
                               "partial_json": pending["args"]}})

        def flush_pending_tools():
            for idx in list(pending_tools):
                flush_tool(idx)

        keepalive = STREAM_KEEPALIVE_SECONDS
        client_gone = False
        reader = _KeepaliveReader(resp.readline)
        try:
            while True:
                timeout = None
                if keepalive:
                    timeout = max(
                        0.0, keepalive - (time.monotonic() - last_sent))
                try:
                    raw_line = reader.get(timeout)
                except queue.Empty:
                    # Anthropic ping: legal between any events, and
                    # the only sign of life during a long silent
                    # reasoning phase upstream.
                    send("ping", {"type": "ping"})
                    continue
                except StopIteration:
                    break
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError):
                    stream_error = True
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                    for field in ("completion_tokens", "prompt_tokens"):
                        value = usage.get(field)
                        if isinstance(value, int) and not isinstance(value, bool) \
                                and value >= 0:
                            if field == "completion_tokens":
                                usage_tokens = value
                            else:
                                prompt_tokens = value
                    details = usage.get("prompt_tokens_details")
                    if isinstance(details, dict):
                        value = details.get("cached_tokens")
                        if isinstance(value, int) \
                                and not isinstance(value, bool) and value >= 0:
                            cached_tokens = value
                choices = chunk.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices \
                    and isinstance(choices[0], dict) else {}
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") \
                    if isinstance(choice.get("delta"), dict) else {}
                reasoning = _reasoning_of(delta)
                if reasoning:
                    if open_block != "thinking":
                        close_block()
                        block_index += 1
                        open_block = "thinking"
                        send("content_block_start",
                             {"type": "content_block_start",
                              "index": block_index,
                              "content_block": {"type": "thinking",
                                                "thinking": "",
                                                "signature": ""}})
                    output_chars += len(reasoning)
                    send("content_block_delta",
                         {"type": "content_block_delta",
                          "index": block_index,
                          "delta": {"type": "thinking_delta",
                                    "thinking": reasoning}})
                content = delta.get("content")
                if isinstance(content, str) and content:
                    flush_pending_tools()
                    if open_block != "text":
                        close_block()
                        block_index += 1
                        open_block = "text"
                        send("content_block_start", {"type": "content_block_start",
                             "index": block_index,
                             "content_block": {"type": "text", "text": ""}})
                    output_chars += len(content)
                    send("content_block_delta", {"type": "content_block_delta",
                         "index": block_index,
                         "delta": {"type": "text_delta", "text": content}})
                calls = delta.get("tool_calls")
                for pos, call in enumerate(calls if isinstance(calls, list)
                                           else []):
                    if not isinstance(call, dict):
                        continue
                    idx = call.get("index", pos)
                    if not isinstance(idx, int) or isinstance(idx, bool):
                        idx = pos
                    fn = call.get("function") \
                        if isinstance(call.get("function"), dict) else {}
                    arguments = fn.get("arguments")
                    if not isinstance(arguments, str):
                        arguments = ""
                    if idx in tool_blocks:
                        # Block already started; a late name fragment
                        # cannot be applied, so only arguments count.
                        if arguments:
                            output_chars += len(arguments)
                            send("content_block_delta",
                                 {"type": "content_block_delta",
                                  "index": tool_blocks[idx],
                                  "delta": {"type": "input_json_delta",
                                            "partial_json": arguments}})
                        continue
                    pending = pending_tools.setdefault(
                        idx, {"id": None, "name": "", "args": ""})
                    if isinstance(call.get("id"), str) and call["id"] \
                            and not pending["id"]:
                        pending["id"] = call["id"]
                    name = fn.get("name")
                    if isinstance(name, str) and name:
                        # Tool names are short; cap accumulation so a
                        # misbehaving upstream cannot grow it forever.
                        pending["name"] = merge_tool_name(
                            pending["name"], name)[:256]
                    if arguments:
                        pending["args"] += arguments
                    # Arguments starting means the name phase is over
                    # for well-behaved providers. Hold only while the
                    # name is still empty (arguments before name) or
                    # the buffered arguments are implausibly large.
                    if pending["args"] and (pending["name"]
                                            or len(pending["args"]) > 1048576):
                        flush_tool(idx)
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError):
            # Client hung up (often first seen on a keepalive ping);
            # not an upstream failure, so no cooldown, and there is
            # nobody left to send terminal events to.
            client_gone = True
        except (http.client.HTTPException, ssl.SSLError, OSError,
                TimeoutError):
            stream_error = True
        finally:
            reader.close()
        if client_gone:
            return

        # A tool call with a name but no arguments (or a stream that
        # died mid-name) still gets its block before the terminal
        # message_delta / error event.
        flush_pending_tools()
        close_block()
        if stream_error or not (saw_done or finish_reason):
            # Never report a truncated stream as a successful completion:
            # the agent would keep editing files on half an answer.
            record_failure(model_id, 502)
            send("error", {"type": "error", "error": {
                "type": "api_error",
                "message": "upstream stream ended prematurely"}})
        else:
            # Anthropic usage is cumulative and message_delta is where
            # clients read final counts. OpenAI prompt_tokens includes
            # cached tokens; Anthropic input_tokens excludes them, so
            # split cached reads out instead of double-counting.
            final_usage = {"output_tokens": usage_tokens
                           or max(1, output_chars // 4)}
            if prompt_tokens is not None:
                cached = min(cached_tokens or 0, prompt_tokens)
                final_usage["input_tokens"] = prompt_tokens - cached
                if cached_tokens is not None:
                    final_usage["cache_read_input_tokens"] = cached
            send("message_delta", {"type": "message_delta",
                 "delta": {"stop_reason": _STOP_REASONS.get(finish_reason, "end_turn"),
                           "stop_sequence": None},
                 "usage": final_usage})
            send("message_stop", {"type": "message_stop"})
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows SO_REUSEADDR permits binding a live port, which breaks
    # restart detection there; keep reuse only where it is safe.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            TimeoutError, socket.timeout)):
            log_line(f"connection closed: {type(exc).__name__}")
            return
        super().handle_error(request, client_address)


def main():
    if "--claude" in sys.argv:
        # Everything after --claude belongs to Claude Code.
        idx = sys.argv.index("--claude")
        raise SystemExit(launch_claude_code(sys.argv[idx + 1:]))
    if "--generate-key" in sys.argv:
        if _KEY_FROM_ENV:
            raise SystemExit(
                "Error: GATEWAY_API_KEY is set in .env and takes "
                "precedence over .gateway_key. Edit .env, then restart "
                "the server (a running server keeps its old key).")
        print(rotate_gateway_key())
        print("Restart the server for the new key to take effect.",
              file=sys.stderr)
        return
    if "--restarted" in sys.argv:
        time.sleep(1.0)  # let the old process release the port
    if sys.version_info < (3, 9):
        raise SystemExit("Error: Python 3.9 or newer is required. "
                         f"You are running {sys.version.split()[0]}.")
    try:
        server = GatewayServer((HOST, PORT), Handler)
    except OSError as exc:
        raise SystemExit(
            f"Error: could not start on http://{HOST}:{PORT} ({exc}). "
            "Is another copy of the router already running? "
            "Stop it, or set a different PORT in .env.")
    print(f"Switchyard: http://{HOST}:{PORT}")
    print(f"Setup wizard:    {setup_url()}")
    print(f"Gateway API key: {GATEWAY_API_KEY}"
          + ("  <- auto-generated, saved in .gateway_key" if _KEY_WAS_GENERATED else ""))
    print(f"Configured providers: {', '.join(configured_providers()) or 'none yet — add keys to .env'}")
    print(f"Smart-routing chain: {' -> '.join(FALLBACK_CHAIN)}")
    print("Claude Code:")
    print(f"  export ANTHROPIC_BASE_URL=http://{HOST}:{PORT}")
    print(f"  export ANTHROPIC_AUTH_TOKEN={GATEWAY_API_KEY}")
    print("  export ANTHROPIC_MODEL=auto")
    print("  export ANTHROPIC_SMALL_FAST_MODEL=auto")
    if should_open_setup(sys.argv):
        # The socket is already listening (the constructor binds and
        # activates it), so the browser cannot beat the server to the
        # port. Daemon thread: webbrowser.open may block with a
        # text-mode browser, and serving must not wait for it.
        threading.Thread(target=open_setup_page, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
