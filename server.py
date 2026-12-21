#!/usr/bin/env python3
"""
Rajesh AI Router — your own legitimate AI gateway for Claude Code.

Combines YOUR OWN provider accounts (OpenRouter, Requesty, Kilo,
Groq, Gemini, DeepSeek, Cerebras, Ollama) behind one endpoint and one
auto-generated key, with smart fallback: when one provider hits its
limit (429) or errors, the next provider in the chain is tried
automatically, and the limited one is put on cooldown.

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
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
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

def _env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(
            f"Error: {name} must be a whole number, got {raw!r}. "
            f"Fix it in your .env file (example: {name}={default}).")


HOST = os.environ.get("HOST", "127.0.0.1")
PORT = _env_int("PORT", 8787)
UPSTREAM_TIMEOUT = _env_int("UPSTREAM_TIMEOUT_SECONDS", 180)
COOLDOWN_SECONDS = _env_int("COOLDOWN_SECONDS", 300)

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

_cooldowns = {}          # "provider/model" -> epoch when it may be retried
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
    {"id": "ollama", "name": "Ollama (local)", "badge": "Local · private",
     "desc": "Local models on your own machine; install Ollama and pull a model first",
     "url": "https://ollama.com/download", "model": "llama3.1"},
]


def is_configured(provider):
    if provider not in PROVIDERS:
        return False
    if provider in KEY_OPTIONAL:
        return True
    env = PROVIDERS[provider][1]
    return env is None or bool(provider_key(env))


def configured_providers():
    return [name for name in PROVIDERS if is_configured(name)]


def on_cooldown(model_id):
    with _cooldown_lock:
        return _cooldowns.get(model_id, 0) > time.time()


def start_cooldown(model_id, seconds=None):
    with _cooldown_lock:
        _cooldowns[model_id] = time.time() + (seconds or COOLDOWN_SECONDS)


# --------------------------------------------------------------------------
# Gateway key: from .env, else auto-generated once and saved locally.
# --------------------------------------------------------------------------

_KEY_FILE = os.path.join(BASE_DIR, ".gateway_key")


def load_or_create_gateway_key():
    key = os.environ.get("GATEWAY_API_KEY", "")
    if key:
        return key, False
    if os.path.exists(_KEY_FILE):
        with open(_KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip(), False
    key = "rajesh-" + secrets.token_urlsafe(32)
    with open(_KEY_FILE, "w", encoding="utf-8") as fh:
        fh.write(key)
    os.chmod(_KEY_FILE, 0o600)
    return key, True


GATEWAY_API_KEY, _KEY_WAS_GENERATED = load_or_create_gateway_key()


def rotate_gateway_key():
    global GATEWAY_API_KEY
    GATEWAY_API_KEY = "rajesh-" + secrets.token_urlsafe(32)
    with open(_KEY_FILE, "w", encoding="utf-8") as fh:
        fh.write(GATEWAY_API_KEY)
    os.chmod(_KEY_FILE, 0o600)
    return GATEWAY_API_KEY


# --------------------------------------------------------------------------
# Upstream calling with fallback
# --------------------------------------------------------------------------

class UpstreamFailure(Exception):
    def __init__(self, model_id, status, body):
        super().__init__(f"{model_id} -> {status}")
        self.model_id, self.status, self.body = model_id, status, body


def candidates_for(requested_model):
    """Ordered list of provider/model ids to try for this request."""
    if requested_model in ("auto", "", None) or requested_model.startswith("claude"):
        chain = [m for m in FALLBACK_CHAIN if is_configured(m.split("/", 1)[0])]
        ready = [m for m in chain if not on_cooldown(m)]
        return ready or chain  # if everything is cooling down, try anyway
    return [requested_model]


def call_upstream(model_id, payload):
    """POST to one provider. Returns the open response on HTTP < 400,
    raises UpstreamFailure otherwise (so the caller can fall back)."""
    provider, upstream_model = model_id.split("/", 1)
    base_url, env_var = PROVIDERS[provider]
    key = provider_key(env_var)
    if env_var and not key and provider not in KEY_OPTIONAL:
        raise UpstreamFailure(model_id, 503, f"{env_var} is not set in .env")
    body = dict(payload, model=upstream_model)
    # A real User-Agent matters: some providers sit behind Cloudflare,
    # which blocks Python's default "Python-urllib" signature with
    # HTTP 403 error 1010 even when the API key is perfectly valid.
    headers = {"Content-Type": "application/json",
               "Accept": "application/json",
               "User-Agent": "Rajesh-AI-Router/1.0 (OpenAI-compatible gateway)"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if provider == "openrouter":
        headers["X-Title"] = "Rajesh AI Router"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        resp = urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        if exc.code == 429:
            retry_after = exc.headers.get("Retry-After", "")
            start_cooldown(model_id, int(retry_after) if retry_after.isdigit() else None)
        raise UpstreamFailure(model_id, exc.code, detail)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UpstreamFailure(model_id, 502, str(getattr(exc, "reason", exc)))
    if resp.status >= 400:
        raise UpstreamFailure(model_id, resp.status,
                              resp.read().decode("utf-8", "replace")[:500])
    return resp


def call_with_fallback(requested_model, payload):
    """Try each candidate in order; return (model_id, response)."""
    failures = []
    for model_id in candidates_for(requested_model):
        if "/" not in model_id or model_id.split("/", 1)[0] not in PROVIDERS:
            failures.append(UpstreamFailure(model_id, 400, "unknown provider"))
            continue
        try:
            return model_id, call_upstream(model_id, payload)
        except UpstreamFailure as exc:
            failures.append(exc)
            sys.stderr.write(f"fallback: {exc.model_id} failed ({exc.status}): "
                             f"{exc.body[:300]}\n")
    if failures:
        last = failures[-1]
        raise UpstreamFailure(
            last.model_id, last.status,
            "All providers failed: " +
            "; ".join(f"{f.model_id} ({f.status})" for f in failures) +
            f". Last error: {last.body}")
    raise UpstreamFailure(
        requested_model or "auto", 503,
        "No provider in the routing chain has a saved API key yet. "
        "Open http://127.0.0.1:8787/setup, paste a key, and press Done "
        "(Test alone does not save the key).")


# --------------------------------------------------------------------------
# Anthropic <-> OpenAI translation (for Claude Code)
# --------------------------------------------------------------------------

def _text_of(blocks):
    if isinstance(blocks, str):
        return blocks
    return "".join(b.get("text", "") for b in blocks or []
                   if isinstance(b, dict) and b.get("type") == "text")


def anthropic_to_openai(req):
    messages = []
    system_text = _text_of(req.get("system"))
    if system_text:
        messages.append({"role": "system", "content": system_text})
    for msg in req.get("messages", []):
        role, content = msg.get("role"), msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        text_parts, tool_calls, tool_results, images = [], [], [], []
        for block in content or []:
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
                tool_results.append({
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id", ""),
                    "content": _text_of(block.get("content")) or "(no output)",
                })
            elif btype == "image":
                src = block.get("source", {})
                if src.get("type") == "base64":
                    images.append({"type": "image_url", "image_url": {
                        "url": f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}"}})
        messages.extend(tool_results)
        if role == "assistant":
            entry = {"role": "assistant", "content": "".join(text_parts) or None}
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
        } for t in req["tools"]]
        choice = req.get("tool_choice") or {}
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


def openai_to_anthropic(resp_json, model_id):
    choice = (resp_json.get("choices") or [{}])[0]
    message = choice.get("message", {})
    content = []
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        fn = call.get("function", {})
        try:
            tool_input = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            tool_input = {"_raw": fn.get("arguments", "")}
        content.append({"type": "tool_use",
                        "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
                        "name": fn.get("name", ""), "input": tool_input})
    if not content:
        content = [{"type": "text", "text": ""}]
    usage = resp_json.get("usage", {})
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message", "role": "assistant", "model": model_id,
        "content": content,
        "stop_reason": _STOP_REASONS.get(choice.get("finish_reason"), "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens", 0),
                  "output_tokens": usage.get("completion_tokens", 0)},
    }


# --------------------------------------------------------------------------
# Setup wizard: save keys to .env, restart, open Claude Code
# --------------------------------------------------------------------------

def save_env(updates):
    """Update .env in place, preserving unrelated lines and comments."""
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
                out.append(f"{name}={updates[name]}")
                seen.add(name)
                continue
        out.append(line)
    for name, value in updates.items():
        if name not in seen:
            out.append(f"{name}={value}")
    with open(env_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    for name, value in updates.items():
        os.environ[name] = value


def restart_server():
    """Spawn a fresh copy of this server, then exit this one."""
    def _restart():
        time.sleep(0.6)
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--restarted"],
                         cwd=BASE_DIR)
        os._exit(0)
    threading.Thread(target=_restart, daemon=True).start()


def open_claude_code():
    """Open Claude Code in a new terminal, wired to this router."""
    env = dict(os.environ,
               ANTHROPIC_BASE_URL=f"http://{HOST}:{PORT}",
               ANTHROPIC_AUTH_TOKEN=GATEWAY_API_KEY,
               ANTHROPIC_MODEL="auto",
               ANTHROPIC_SMALL_FAST_MODEL="auto",
               ANTHROPIC_CUSTOM_MODEL_OPTION="auto",
               ANTHROPIC_CUSTOM_MODEL_OPTION_NAME="Smart routing (auto)",
               ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION="Rajesh AI Router fallback chain")
    # Claude Code may use the wrong credential if both are set.
    env.pop("ANTHROPIC_API_KEY", None)
    system = platform.system()
    try:
        if system == "Windows":
            bat = os.path.join(BASE_DIR, "claude-code.bat")
            subprocess.Popen(["cmd", "/c", "start", "cmd", "/k", bat],
                             cwd=BASE_DIR, env=env)
        elif system == "Darwin":
            script = (f'unset ANTHROPIC_API_KEY; '
                      f'export ANTHROPIC_BASE_URL=http://{HOST}:{PORT} '
                      f'ANTHROPIC_AUTH_TOKEN={GATEWAY_API_KEY} '
                      f'ANTHROPIC_MODEL=auto ANTHROPIC_SMALL_FAST_MODEL=auto; claude')
            subprocess.Popen(["osascript", "-e",
                              f'tell application "Terminal" to do script "{script}"'],
                             env=env)
        else:
            for term in (["gnome-terminal", "--"], ["konsole", "-e"], ["xterm", "-e"]):
                try:
                    subprocess.Popen(term + ["bash", "-lc", "claude"], env=env)
                    break
                except FileNotFoundError:
                    continue
            else:
                return False, "No terminal found. Run claude-code.bat / set the env vars manually."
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
              <button type="button" onclick="move(this,-1)" title="Move up">↑</button>
              <button type="button" onclick="move(this,1)" title="Move down">↓</button>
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
<html lang="bn"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rajesh AI Router — Setup</title>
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
<h1>Rajesh AI Router — Setup</h1>
<p>For each provider you want to use, click <b>Get an API key</b>, create an account on that provider's site, then paste your key here. Use the arrows to set the order — the top provider is tried first, and if it errors or is rate-limited (429) the router automatically falls back to the next one. Untick anything you do not want. Press <b>Done</b> to save and restart the server.</p>
<p class="muted">Gateway key (for Claude Code):
<code id="gwkey">{html.escape(GATEWAY_API_KEY)}</code>
<button type="button" onclick="navigator.clipboard.writeText(document.getElementById('gwkey').textContent)">Copy</button></p>
<div id="cards">{''.join(cards)}</div>
<div id="msg"></div>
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
  const [status, data] = await post('/setup/save', {{providers: items}});
  if (!data.ok) {{ msg.textContent = '✗ ' + (data.error || status); return; }}
  for (let i = 0; i < 30; i++) {{
    await new Promise(r => setTimeout(r, 700));
    try {{ const h = await fetch('/health'); if (h.ok) break; }} catch (e) {{}}
  }}
  msg.innerHTML = '✓ Done! Smart routing is on: <b>' + data.chain.join(' → ') + '</b>';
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

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # never log prompts or keys
        sys.stderr.write("%s %s\n" % (self.command, self.path))

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- helpers -----------------------------------------------------------
    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def error_json(self, status, message, anthropic=False):
        if anthropic:
            self.send_json(status, {"type": "error", "error": {
                "type": "api_error", "message": message}})
        else:
            self.send_json(status, {"error": {"message": message,
                                               "type": "gateway_error"}})

    def authorised(self):
        return (self.headers.get("Authorization", "") == f"Bearer {GATEWAY_API_KEY}"
                or self.headers.get("x-api-key", "") == GATEWAY_API_KEY)

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    # -- GET ---------------------------------------------------------------
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            with _cooldown_lock:
                cooling = {m: max(0, int(until - time.time()))
                           for m, until in _cooldowns.items() if until > time.time()}
            self.send_json(200, {"status": "ok",
                                 "providers": configured_providers(),
                                 "fallback_chain": FALLBACK_CHAIN,
                                 "cooling_down_seconds": cooling})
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
            self.wfile.write(body)
        else:
            self.error_json(404, "Not found.")

    def _is_loopback(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    # -- POST --------------------------------------------------------------
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        if path.startswith("/setup/"):
            return self._setup_post(path)
        if not self.authorised():
            return self.error_json(401, "Invalid or missing gateway API key.",
                                   anthropic=path.startswith("/v1/messages"))
        try:
            req = self.read_json_body()
        except (ValueError, json.JSONDecodeError):
            return self.error_json(400, "Request body must be valid JSON.")
        if path == "/admin/generate-key":
            self.send_json(200, {"gateway_api_key": rotate_gateway_key(),
                                 "note": "Old key no longer works. Update Claude Code."})
        elif path == "/v1/messages/count_tokens":
            text = json.dumps(req)
            self.send_json(200, {"input_tokens": max(1, len(text) // 4)})
        elif path == "/v1/messages":
            self._anthropic_messages(req)
        elif path == "/v1/chat/completions":
            self._openai_chat(req)
        else:
            self.error_json(404, "Not found. Use /v1/messages or /v1/chat/completions.")

    def _setup_post(self, path):
        # Local-only, and require our custom header so random websites
        # cannot POST to the setup endpoints from the user's browser.
        if not self._is_loopback() or self.headers.get("X-Setup") != "1":
            return self.error_json(403, "Setup is only available from this computer.")
        try:
            req = self.read_json_body()
        except (ValueError, json.JSONDecodeError):
            return self.error_json(400, "Request body must be valid JSON.")

        if path == "/setup/test":
            provider = req.get("provider", "")
            model = (req.get("model") or "").strip()
            if provider not in PROVIDERS or not model:
                return self.send_json(200, {"ok": False, "error": "model ID required"})
            env_var = PROVIDERS[provider][1]
            old_key = os.environ.get(env_var, "") if env_var else ""
            if env_var and req.get("key"):
                os.environ[env_var] = req["key"].strip()
            try:
                resp = call_upstream(f"{provider}/{model}", {
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1, "stream": False})
                resp.read()
                resp.close()
                self.send_json(200, {"ok": True})
            except UpstreamFailure as exc:
                self.send_json(200, {"ok": False,
                                     "error": f"{exc.status}: {exc.body[:160]}"})
            finally:
                if env_var:
                    os.environ[env_var] = old_key
            return

        if path == "/setup/save":
            global FALLBACK_CHAIN
            updates, chain = {}, []
            for item in req.get("providers", []):
                provider = item.get("provider", "")
                if provider not in PROVIDERS:
                    continue
                env_var = PROVIDERS[provider][1]
                if env_var and (item.get("key") or "").strip():
                    updates[env_var] = item["key"].strip()
                if item.get("enabled") and (item.get("model") or "").strip():
                    chain.append(f"{provider}/{item['model'].strip()}")
            if not chain:
                return self.send_json(200, {"ok": False,
                                            "error": "enable at least one provider"})
            updates["FALLBACK_CHAIN"] = ",".join(chain)
            save_env(updates)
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

    def _openai_chat(self, req):
        try:
            _model_id, resp = call_with_fallback(req.get("model", "auto"), req)
        except UpstreamFailure as exc:
            return self.error_json(exc.status if exc.status >= 400 else 502, exc.body)
        with resp:
            self.send_response(resp.status)
            self.send_header("Content-Type",
                             resp.headers.get("Content-Type", "application/json"))
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _anthropic_messages(self, req):
        payload = anthropic_to_openai(req)
        try:
            model_id, resp = call_with_fallback(req.get("model", "auto"), payload)
        except UpstreamFailure as exc:
            return self.error_json(exc.status if exc.status >= 400 else 502,
                                   exc.body, anthropic=True)
        with resp:
            if req.get("stream"):
                self._stream_anthropic(resp, model_id)
            else:
                data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
                self.send_json(200, openai_to_anthropic(data, model_id))

    def _stream_anthropic(self, resp, model_id):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def send(event, data):
            chunk = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()

        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        send("message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model_id,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        send("ping", {"type": "ping"})

        block_index = -1
        open_block = None          # "text" or tool-call key
        tool_blocks = {}           # upstream tool index -> block index
        finish_reason = "stop"
        output_chars = 0

        def close_block():
            nonlocal open_block
            if open_block is not None:
                send("content_block_stop",
                     {"type": "content_block_stop", "index": block_index})
                open_block = None

        for raw_line in resp:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            choice = (chunk.get("choices") or [{}])[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta", {})
            if delta.get("content"):
                if open_block != "text":
                    close_block()
                    block_index += 1
                    open_block = "text"
                    send("content_block_start", {"type": "content_block_start",
                         "index": block_index,
                         "content_block": {"type": "text", "text": ""}})
                output_chars += len(delta["content"])
                send("content_block_delta", {"type": "content_block_delta",
                     "index": block_index,
                     "delta": {"type": "text_delta", "text": delta["content"]}})
            for call in delta.get("tool_calls") or []:
                idx = call.get("index", 0)
                fn = call.get("function", {})
                if idx not in tool_blocks:
                    close_block()
                    block_index += 1
                    tool_blocks[idx] = block_index
                    open_block = f"tool:{idx}"
                    send("content_block_start", {"type": "content_block_start",
                         "index": block_index,
                         "content_block": {"type": "tool_use",
                                           "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
                                           "name": fn.get("name", ""), "input": {}}})
                if fn.get("arguments"):
                    output_chars += len(fn["arguments"])
                    send("content_block_delta", {"type": "content_block_delta",
                         "index": tool_blocks[idx],
                         "delta": {"type": "input_json_delta",
                                   "partial_json": fn["arguments"]}})
        close_block()
        send("message_delta", {"type": "message_delta",
             "delta": {"stop_reason": _STOP_REASONS.get(finish_reason, "end_turn"),
                       "stop_sequence": None},
             "usage": {"output_tokens": max(1, output_chars // 4)}})
        send("message_stop", {"type": "message_stop"})
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main():
    if "--generate-key" in sys.argv:
        print(rotate_gateway_key())
        return
    if "--restarted" in sys.argv:
        time.sleep(1.0)  # let the old process release the port
    if sys.version_info < (3, 9):
        raise SystemExit("Error: Python 3.9 or newer is required. "
                         f"You are running {sys.version.split()[0]}.")
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        raise SystemExit(
            f"Error: could not start on http://{HOST}:{PORT} ({exc}). "
            "Is another copy of the router already running? "
            "Stop it, or set a different PORT in .env.")
    print(f"Rajesh AI Router: http://{HOST}:{PORT}")
    print(f"Setup wizard:    http://{HOST}:{PORT}/setup")
    print(f"Gateway API key: {GATEWAY_API_KEY}"
          + ("  <- auto-generated, saved in .gateway_key" if _KEY_WAS_GENERATED else ""))
    print(f"Configured providers: {', '.join(configured_providers()) or 'none yet — add keys to .env'}")
    print(f"Smart-routing chain: {' -> '.join(FALLBACK_CHAIN)}")
    print("Claude Code:")
    print(f"  export ANTHROPIC_BASE_URL=http://{HOST}:{PORT}")
    print(f"  export ANTHROPIC_AUTH_TOKEN={GATEWAY_API_KEY}")
    print("  export ANTHROPIC_MODEL=auto")
    print("  export ANTHROPIC_SMALL_FAST_MODEL=auto")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
