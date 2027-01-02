"""Switchyard tests: stdlib unittest, fake loopback upstream, no real
provider calls. Imports a temp copy of server.py with a test gateway
key so no .gateway_key/.env is created in the repo tree."""
import http.client
import importlib.util
import io
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEST_KEY = "test-gateway-key-0123456789abcdef0123456789"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length) or b"{}")
        model = req.get("model", "")
        if model == "m-401":
            body = b'{"error":{"message":"Incorrect API key: sk-secret-LEAK123456"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif model == "m-429":
            body = b'{"error":{"message":"rate limited"}}'
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif model == "m-html":
            body = b"<html><body>challenge</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif model == "m-truncate":
            payload = (b'data: {"choices":[{"delta":{"content":"hel"},'
                       b'"finish_reason":null}]}\n\n')
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload) + 500))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.connection.close()
        elif model == "m-stream-strict" and "stream_options" in req:
            body = b'{"error":{"message":"unknown field stream_options"}}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif model in ("m-tool-frag", "m-tool-noargs"):
            def chunk(call=None, finish=None):
                delta = {"tool_calls": [call]} if call else {}
                return ("data: " + json.dumps({"choices": [
                    {"delta": delta, "finish_reason": finish}]})
                    + "\n\n").encode()
            if model == "m-tool-frag":
                # Name split across chunks, id only on the first,
                # arguments after the name completes.
                payload = (
                    chunk({"index": 0, "id": "call_1", "function": {
                        "name": "get_", "arguments": ""}})
                    + chunk({"index": 0, "function": {
                        "name": "weather", "arguments": ""}})
                    + chunk({"index": 0, "function": {
                        "arguments": '{"city":'}})
                    + chunk({"index": 0, "function": {
                        "arguments": '"Dhaka"}'}})
                    + chunk(finish="tool_calls")
                    + b"data: [DONE]\n\n")
            else:  # name only, no arguments ever
                payload = (
                    chunk({"index": 0, "id": "call_2", "function": {
                        "name": "ping_tool", "arguments": ""}})
                    + chunk(finish="tool_calls")
                    + b"data: [DONE]\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif model in ("m-stream-ok", "m-stream-strict", "m-stream-usage"):
            if model == "m-stream-usage":
                assert req.get("stream_options") == {"include_usage": True}
            usage_chunk = (
                b'data: {"choices":[],"usage":{"prompt_tokens":100,'
                b'"completion_tokens":7,"total_tokens":107,'
                b'"prompt_tokens_details":{"cached_tokens":40}}}\n\n'
            ) if model == "m-stream-usage" else b""
            payload = (
                b'data: {"choices":[{"delta":{"content":"hello"},'
                b'"finish_reason":null}]}\n\n'
                b'data: {"choices":[{"delta":{},'
                b'"finish_reason":"stop"}]}\n\n'
                + usage_chunk +
                b"data: [DONE]\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif model in ("m-stream-slow", "m-stream-reasoning",
                       "m-stream-unforwarded"):
            def sse(delta, finish=None):
                return ("data: " + json.dumps({"choices": [
                    {"delta": delta, "finish_reason": finish}]})
                    + "\n\n").encode()
            if model == "m-stream-slow":
                parts = [(sse({"content": "hel"}), 0.5),
                         (sse({"content": "lo"})
                          + sse({}, finish="stop")
                          + b"data: [DONE]\n\n", 0)]
            elif model == "m-stream-unforwarded":
                # Role-only deltas are not forwarded to the client;
                # upstream stays busy while the client sees silence.
                parts = [(sse({"role": "assistant"}), 0.1)
                         for _ in range(5)]
                parts.append((sse({"content": "done"})
                              + sse({}, finish="stop")
                              + b"data: [DONE]\n\n", 0))
            else:
                parts = [(sse({"reasoning_content": "thinking "}), 0.01)
                         for _ in range(3)]
                parts.append((sse({"content": "done"})
                              + sse({}, finish="stop")
                              + b"data: [DONE]\n\n", 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length",
                             str(sum(len(part) for part, _ in parts)))
            self.end_headers()
            for part, delay in parts:
                self.wfile.write(part)
                self.wfile.flush()
                if delay:
                    time.sleep(delay)
        else:  # m-good / m-usage-null / anything else
            usage = None if model == "m-usage-null" else {
                "prompt_tokens": 11, "completion_tokens": 3}
            body = json.dumps({
                "choices": [{"message": {"content": "ok"},
                             "finish_reason": "stop"}],
                "usage": usage}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def load_server(upstream_port):
    tmp = tempfile.mkdtemp(prefix="switchyard-test-")
    shutil.copy(os.path.join(REPO, "server.py"), os.path.join(tmp, "server.py"))
    env = {
        "GATEWAY_API_KEY": TEST_KEY,
        "OPENROUTER_API_KEY": "fake-openrouter-key",
        "GROQ_API_KEY": "fake-groq-key",
        "OPENROUTER_BASE_URL": f"http://127.0.0.1:{upstream_port}/v1",
        "GROQ_BASE_URL": f"http://127.0.0.1:{upstream_port}/v1",
        "FALLBACK_CHAIN": "openrouter/m-good,groq/m-good",
    }
    # Provider keys are read from os.environ at call time, so the fake
    # env stays installed for the whole test class (fake values only).
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(
        "switchyard_server", os.path.join(tmp, "server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._test_tmp = tmp
    return module


class SwitchyardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.mod = load_server(cls.upstream.server_address[1])
        cls.gateway = cls.mod.GatewayServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.gateway.server_address[1]
        threading.Thread(target=cls.gateway.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.gateway.shutdown()
        cls.upstream.shutdown()
        shutil.rmtree(cls.mod._test_tmp, ignore_errors=True)

    def setUp(self):
        self.mod._cooldowns.clear()
        self.mod._failures.clear()
        self.mod.FALLBACK_CHAIN = ["openrouter/m-good", "groq/m-good"]
        self.mod.restart_server = lambda: None
        self.mod.STREAM_KEEPALIVE_SECONDS = 15

    def request(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        conn.request(method, path, body=payload, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def auth(self):
        return {"Authorization": f"Bearer {TEST_KEY}",
                "Content-Type": "application/json"}

    # P0-2 auth
    def test_missing_auth_rejected(self):
        status, _, _ = self.request("GET", "/v1/models")
        self.assertEqual(status, 401)

    def test_wrong_auth_rejected_right_auth_ok(self):
        status, _, _ = self.request(
            "GET", "/v1/models", headers={"x-api-key": "wrong"})
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/v1/models", headers=self.auth())
        self.assertEqual(status, 200)

    def test_empty_key_file_regenerates(self):
        mod = self.mod
        key_file = os.path.join(mod._test_tmp, "empty_key")
        open(key_file, "w").close()
        old_file, old_env = mod._KEY_FILE, os.environ.get("GATEWAY_API_KEY")
        mod._KEY_FILE = key_file
        os.environ.pop("GATEWAY_API_KEY", None)
        try:
            key, generated = mod.load_or_create_gateway_key()
        finally:
            mod._KEY_FILE = old_file
            if old_env is not None:
                os.environ["GATEWAY_API_KEY"] = old_env
        self.assertTrue(generated)
        self.assertGreaterEqual(len(key), 32)

    def test_short_env_key_refused(self):
        os.environ["GATEWAY_API_KEY"] = "short"
        try:
            with self.assertRaises(SystemExit):
                self.mod.load_or_create_gateway_key()
        finally:
            os.environ.pop("GATEWAY_API_KEY", None)

    # P0-3 host validation / key not rendered
    def test_evil_host_rejected_everywhere(self):
        for path in ("/setup", "/health", "/v1/models"):
            status, _, _ = self.request(
                "GET", path, headers={"Host": "evil.example:8787"})
            self.assertEqual(status, 421, path)

    def test_localhost_host_ok_and_security_headers(self):
        status, headers, _ = self.request(
            "GET", "/health", headers={"Host": "localhost:8787"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'",
                      headers.get("Content-Security-Policy", ""))

    def test_health_unauthenticated_is_status_only(self):
        # Liveness must not double as reconnaissance: providers,
        # chain and cooldowns need the gateway key.
        for headers in (None, {"Authorization": "Bearer wrong-key"}):
            status, hdrs, body = self.request(
                "GET", "/health", headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"status": "ok"})
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            self.assertNotIn(b"openrouter", body)

    def test_health_authenticated_detail_and_metrics(self):
        mod = self.mod
        saved = mod._PROCESS_STARTED_AT
        mod._PROCESS_STARTED_AT = time.monotonic() - 65
        try:
            status, hdrs, body = self.request(
                "GET", "/health", headers=self.auth())
        finally:
            mod._PROCESS_STARTED_AT = saved
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        detail = json.loads(body)
        self.assertEqual(detail["status"], "ok")
        self.assertIn("openrouter", detail["providers"])
        self.assertEqual(detail["fallback_chain"],
                         ["openrouter/m-good", "groq/m-good"])
        self.assertEqual(detail["cooling_down_seconds"], {})
        self.assertGreaterEqual(detail["uptime_seconds"], 65)
        # This health request itself is in flight while it answers.
        self.assertGreaterEqual(detail["in_flight_requests"], 1)
        self.assertGreaterEqual(detail["requests_total"], 1)
        self.assertEqual(detail["max_concurrent_handlers"],
                         mod.MAX_CONCURRENT_HANDLERS)
        # No key material in the detail view, ever.
        self.assertNotIn(TEST_KEY.encode(), body)

    def test_health_requests_total_counts_and_in_flight_drains(self):
        _, _, body = self.request("GET", "/health", headers=self.auth())
        first = json.loads(body)["requests_total"]
        _, _, body = self.request("GET", "/health", headers=self.auth())
        second = json.loads(body)
        self.assertEqual(second["requests_total"], first + 1)
        # Sequential requests: only the answering one is in flight.
        self.assertEqual(second["in_flight_requests"], 1)

    def test_setup_html_does_not_render_key(self):
        status, _, body = self.request("GET", "/setup")
        self.assertEqual(status, 200)
        self.assertNotIn(TEST_KEY.encode(), body)
        self.assertIn(b"reveal-key", body)

    def test_reveal_key_requires_setup_header(self):
        status, _, _ = self.request("POST", "/setup/reveal-key", body={})
        self.assertEqual(status, 403)
        status, _, body = self.request(
            "POST", "/setup/reveal-key", body={},
            headers={"X-Setup": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["gateway_api_key"], TEST_KEY)

    # CORS: loopback browser UIs only, never /setup or public origins
    def test_cors_preflight_loopback_origin(self):
        status, headers, body = self.request(
            "OPTIONS", "/v1/chat/completions", headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers":
                    "authorization, content-type"})
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"),
                         "http://localhost:3000")
        self.assertIn("POST", headers.get(
            "Access-Control-Allow-Methods", ""))
        allowed = headers.get("Access-Control-Allow-Headers", "")
        self.assertIn("Authorization", allowed)
        self.assertNotIn("X-Setup", allowed)
        self.assertEqual(headers.get("Vary"), "Origin")

    def test_cors_preflight_private_network_loopback_only(self):
        status, headers, _ = self.request(
            "OPTIONS", "/v1/models", headers={
                "Origin": "http://127.0.0.1:8080",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true"})
        self.assertEqual(status, 204)
        self.assertEqual(
            headers.get("Access-Control-Allow-Private-Network"), "true")

    def test_cors_public_origin_and_setup_path_rejected(self):
        for path, origin in (
                ("/v1/chat/completions", "https://evil.example"),
                ("/setup/reveal-key", "http://localhost:3000"),
                ("/admin/generate-key", "http://localhost:3000"),
                ("/v1/models", "http://localhost.evil.example"),
                ("/v1/models", "null")):
            status, headers, _ = self.request(
                "OPTIONS", path, headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST"})
            self.assertEqual(status, 405, (path, origin))
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_cors_actual_response_and_auth_still_required(self):
        # Preflight passing must not weaken auth on the real request,
        # and the 401 must carry CORS headers so the browser UI can
        # read the error instead of a generic network failure.
        status, headers, _ = self.request(
            "GET", "/v1/models",
            headers={"Origin": "http://localhost:3000"})
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"),
                         "http://localhost:3000")
        status, headers, _ = self.request(
            "GET", "/v1/models", headers={
                **self.auth(), "Origin": "https://evil.example"})
        self.assertEqual(status, 200)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    # P0-4 env injection
    def test_save_env_rejects_injection(self):
        with self.assertRaises(ValueError):
            self.mod.save_env({"OPENROUTER_API_KEY": "x\nEVIL=1"})
        with self.assertRaises(ValueError):
            self.mod.save_env({"BAD=NAME": "x"})

    def test_setup_save_rejects_bad_model(self):
        status, _, body = self.request(
            "POST", "/setup/save",
            body={"providers": [{"provider": "openrouter", "enabled": True,
                                 "key": "", "model": "m\nFAKE=1"}]},
            headers={"X-Setup": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["ok"])

    def test_save_env_atomic_and_dedupes(self):
        env_path = os.path.join(self.mod.BASE_DIR, ".env")
        with open(env_path, "w") as fh:
            fh.write("A=1\nA=2\nKEEP=me\n")
        self.mod.save_env({"A": "3"})
        text = open(env_path).read()
        self.assertEqual(text.count("A="), 1)
        self.assertIn("KEEP=me", text)
        self.assertFalse(os.path.exists(env_path + ".tmp"))

    # P0-5 validation / malformed upstream fallback
    def test_list_body_400(self):
        status, _, _ = self.request("POST", "/v1/messages", raw=b"[1,2,3]",
                                    headers=self.auth())
        self.assertEqual(status, 400)

    def test_model_not_string_400(self):
        status, _, _ = self.request(
            "POST", "/v1/messages",
            body={"model": 123, "messages": []}, headers=self.auth())
        self.assertEqual(status, 400)

    def test_malformed_200_falls_back(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-html", "groq/m-good"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto",
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["content"][0]["text"], "ok")

    def test_usage_null_ok(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-usage-null"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto",
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["usage"]["input_tokens"], 0)

    # P0-1 stream truncation
    def test_stream_truncation_emits_error_not_stop(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-truncate"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertIn(b"event: error", body)
        self.assertIn(b"ended prematurely", body)
        self.assertNotIn(b"message_stop", body)
        self.assertNotIn(b"end_turn", body)

    def test_stream_complete_emits_stop(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-stream-ok"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertIn(b"message_stop", body)
        self.assertNotIn(b"event: error", body)

    # Streamed usage fidelity (day 2/30)
    def _stream_body(self, model):
        self.mod.FALLBACK_CHAIN = [f"openrouter/{model}"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        return body

    def test_stream_usage_reported_in_message_delta(self):
        body = self._stream_body("m-stream-usage")
        delta = [json.loads(line[6:]) for line in
                 body.decode().splitlines()
                 if line.startswith("data: ")
                 and '"message_delta"' in line][0]
        # OpenAI prompt_tokens (100) includes 40 cached; Anthropic
        # input_tokens excludes cache reads.
        self.assertEqual(delta["usage"], {
            "output_tokens": 7, "input_tokens": 60,
            "cache_read_input_tokens": 40})

    def test_stream_options_rejection_retries_without_it(self):
        body = self._stream_body("m-stream-strict")
        self.assertIn(b"message_stop", body)
        self.assertNotIn(b"event: error", body)

    def test_stream_options_only_when_streaming(self):
        req = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertNotIn("stream_options",
                         self.mod.anthropic_to_openai(req))
        streamed = self.mod.anthropic_to_openai(dict(req, stream=True))
        self.assertEqual(streamed["stream_options"],
                         {"include_usage": True})

    # Tool-name fragmentation (day 3/30)
    def _stream_events(self, model):
        body = self._stream_body(model)
        return [json.loads(line[6:]) for line in body.decode().splitlines()
                if line.startswith("data: ")]

    def test_fragmented_tool_name_assembled_before_block_start(self):
        events = self._stream_events("m-tool-frag")
        starts = [e for e in events if e["type"] == "content_block_start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["content_block"]["name"], "get_weather")
        self.assertEqual(starts[0]["content_block"]["id"], "call_1")
        partial = "".join(
            e["delta"]["partial_json"] for e in events
            if e["type"] == "content_block_delta")
        self.assertEqual(json.loads(partial), {"city": "Dhaka"})
        delta = [e for e in events if e["type"] == "message_delta"][0]
        self.assertEqual(delta["delta"]["stop_reason"], "tool_use")

    def test_merge_tool_name_shapes(self):
        merge = self.mod.merge_tool_name
        self.assertEqual(merge("", "get_weather"), "get_weather")
        self.assertEqual(merge("get_", "weather"), "get_weather")
        self.assertEqual(merge("get_weather", "get_weather"), "get_weather")
        self.assertEqual(merge("get_", "get_weather"), "get_weather")
        self.assertEqual(merge("get_weather", "get_"), "get_weather")
        self.assertEqual(merge("get_weather", ""), "get_weather")
        self.assertEqual(merge("get_weather", None), "get_weather")

    def test_tool_name_without_arguments_still_emitted(self):
        events = self._stream_events("m-tool-noargs")
        starts = [e for e in events if e["type"] == "content_block_start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["content_block"]["name"], "ping_tool")
        self.assertIn("message_stop", [e["type"] for e in events])

    # Stream keepalive pings (day 4/30)
    def test_slow_stream_gets_anthropic_pings(self):
        self.mod.STREAM_KEEPALIVE_SECONDS = 0.15
        body = self._stream_body("m-stream-slow")
        # One initial ping plus keepalives during the 0.5s silence.
        self.assertGreaterEqual(body.count(b"event: ping"), 3)
        self.assertIn(b"message_stop", body)
        self.assertNotIn(b"event: error", body)

    def test_unforwarded_deltas_do_not_suppress_pings(self):
        # Deadline runs from last byte sent to the client, so busy
        # upstream role-only deltas (never forwarded) still ping.
        self.mod.STREAM_KEEPALIVE_SECONDS = 0.15
        body = self._stream_body("m-stream-unforwarded")
        self.assertGreaterEqual(body.count(b"event: ping"), 3)
        self.assertIn(b"message_stop", body)

    def test_slow_openai_stream_gets_comment_keepalive(self):
        self.mod.STREAM_KEEPALIVE_SECONDS = 0.15
        self.mod.FALLBACK_CHAIN = ["openrouter/m-stream-slow"]
        status, headers, body = self.request(
            "POST", "/v1/chat/completions",
            body={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertGreaterEqual(body.count(b": keepalive"), 2)
        self.assertIn(b"[DONE]", body)
        self.assertNotIn(b"ended prematurely", body)
        self.assertEqual(headers.get("X-Accel-Buffering"), "no")

    def test_keepalive_disabled_sends_no_extra_pings(self):
        self.mod.STREAM_KEEPALIVE_SECONDS = 0
        body = self._stream_body("m-stream-slow")
        self.assertEqual(body.count(b"event: ping"), 1)  # initial only
        self.assertIn(b"message_stop", body)

    def test_keepalive_reader_eof_timeout_and_error(self):
        items = iter([b"a\n", b"b\n"])
        reader = self.mod._KeepaliveReader(lambda: next(items, b""))
        self.assertEqual(reader.get(1), b"a\n")
        self.assertEqual(reader.get(1), b"b\n")
        with self.assertRaises(StopIteration):
            reader.get(1)
        reader.close()

        def boom():
            raise ConnectionResetError("upstream reset")
        reader = self.mod._KeepaliveReader(boom)
        with self.assertRaises(ConnectionResetError):
            reader.get(1)
        reader.close()

        gate = threading.Event()
        reader = self.mod._KeepaliveReader(
            lambda: gate.wait(2) or b"late\n")
        with self.assertRaises(queue.Empty):
            reader.get(0.05)
        reader.close()
        gate.set()

    # P1-6 error mapping / redaction
    def test_upstream_401_maps_502_no_leak(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-401"]
        status, _, body = self.request(
            "POST", "/v1/messages",
            body={"model": "auto",
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 502)
        self.assertNotIn(b"sk-secret", body)
        self.assertNotIn(b"LEAK", body)

    def test_all_429_maps_429_with_retry_after(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-429", "groq/m-429"]
        status, headers, _ = self.request(
            "POST", "/v1/chat/completions",
            body={"model": "auto",
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)

    def test_unknown_provider_400(self):
        status, _, _ = self.request(
            "POST", "/v1/chat/completions",
            body={"model": "nope/model", "messages": []},
            headers=self.auth())
        self.assertEqual(status, 400)

    # P1-7/8 circuit breaker, retry-after, deadline
    def test_retry_after_parsing(self):
        mod = self.mod
        self.assertEqual(mod.parse_retry_after("0"), 0)
        self.assertEqual(mod.parse_retry_after("99999"), 900)
        self.assertIsNone(mod.parse_retry_after("garbage"))
        future = time.strftime("%a, %d %b %Y %H:%M:%S GMT",
                               time.gmtime(time.time() + 120))
        parsed = mod.parse_retry_after(future)
        self.assertTrue(100 <= parsed <= 120)

    def test_cooldown_zero_means_none(self):
        self.mod.start_cooldown("openrouter/m-good", 0)
        self.assertFalse(self.mod.on_cooldown("openrouter/m-good"))

    def test_auth_failure_circuit_breaks(self):
        self.mod.record_failure("openrouter/m-401", 401)
        self.assertTrue(self.mod.on_cooldown("openrouter/m-401"))

    def test_request_deadline_bounds_chain(self):
        mod = self.mod
        original = mod.call_upstream
        calls = []

        def slow(model_id, payload, timeout=None, **kw):
            calls.append(model_id)
            time.sleep(0.3)
            raise mod.UpstreamFailure(model_id, 502, "slow")

        mod.call_upstream = slow
        old_deadline = mod.REQUEST_DEADLINE_SECONDS
        mod.REQUEST_DEADLINE_SECONDS = 0.2
        try:
            with self.assertRaises(mod.UpstreamFailure):
                mod.call_with_fallback("auto", {"messages": []})
        finally:
            mod.call_upstream = original
            mod.REQUEST_DEADLINE_SECONDS = old_deadline
        self.assertEqual(len(calls), 1)

    # P1-9 wizard
    def test_openai_card_present_nine_providers(self):
        ids = [info["id"] for info in self.mod.PROVIDER_INFO]
        self.assertEqual(len(ids), 9)
        self.assertIn("openai", ids)

    def test_save_preserves_unknown_chain_entry(self):
        self.mod.FALLBACK_CHAIN = ["openrouter/m-good", "custom/my-model"]
        status, _, body = self.request(
            "POST", "/setup/save",
            body={"providers": [{"provider": "openrouter", "enabled": True,
                                 "key": "", "model": "m-good"}]},
            headers={"X-Setup": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200)
        chain = json.loads(body)["chain"]
        self.assertIn("custom/my-model", chain)

    def test_done_verifies_health_and_no_innerhtml(self):
        html_text = self.mod.setup_html()
        self.assertNotIn("innerHTML", html_text)
        self.assertIn("did not come back", html_text)
        self.assertIn("textContent", html_text)

    # P1-11/12 HEAD + limits
    def test_head_unknown_404_health_200_no_body(self):
        status, _, body = self.request("HEAD", "/definitely-not-a-route")
        self.assertEqual(status, 404)
        self.assertEqual(body, b"")
        status, _, body = self.request("HEAD", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_oversized_body_413(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/v1/messages")
        conn.putheader("Authorization", f"Bearer {TEST_KEY}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "999999999")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 413)

    def test_config_range_validation(self):
        with self.assertRaises(SystemExit):
            self.mod._env_int("PORT", 8787, 1, 65535) \
                if False else self._bad_port()

    # Tool-result fidelity: is_error + images (Anthropic -> OpenAI)
    def test_tool_result_is_error_prefixed(self):
        payload = self.mod.anthropic_to_openai({"messages": [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "is_error": True, "content": "boom"}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t2",
                 "content": [{"type": "text", "text": "fine"}]}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t3",
                 "is_error": True, "content": []}]},
        ]})
        contents = [m["content"] for m in payload["messages"]
                    if m["role"] == "tool"]
        self.assertEqual(contents,
                         ["Error: boom", "fine", "Error: (no output)"])

    def test_tool_result_image_not_dropped(self):
        payload = self.mod.anthropic_to_openai({"messages": [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": "screenshot:"},
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/png",
                        "data": "aGVsbG8="}}]}]},
        ]})
        self.assertEqual(payload["messages"][0]["role"], "tool")
        self.assertEqual(payload["messages"][0]["content"], "screenshot:")
        image_msg = payload["messages"][1]
        self.assertEqual(image_msg["role"], "user")
        self.assertEqual(image_msg["content"][1]["image_url"]["url"],
                         "data:image/png;base64,aGVsbG8=")

    def test_image_url_source_and_bad_media_type(self):
        payload = self.mod.anthropic_to_openai({"messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image", "source": {
                    "type": "url", "url": "https://example.com/a.png"}},
                {"type": "image", "source": {
                    "type": "base64", "media_type": "text/html",
                    "data": "aGVsbG8="}},
                {"type": "image", "source": {
                    "type": "url", "url": "javascript:alert(1)"}},
            ]},
        ]})
        parts = payload["messages"][0]["content"]
        urls = [p["image_url"]["url"] for p in parts
                if p["type"] == "image_url"]
        self.assertEqual(urls, ["https://example.com/a.png",
                                "data:image/png;base64,aGVsbG8="])

    # Thinking fidelity: reasoning_content <-> thinking blocks
    def test_thinking_blocks_round_trip_as_reasoning_content(self):
        payload = self.mod.anthropic_to_openai({"messages": [
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "step one ",
                 "signature": ""},
                {"type": "redacted_thinking", "data": "opaque"},
                {"type": "thinking", "thinking": "step two",
                 "signature": ""},
                {"type": "tool_use", "id": "t1", "name": "get_weather",
                 "input": {"city": "Dhaka"}}]},
            {"role": "user", "content": [
                {"type": "thinking", "thinking": "not assistant",
                 "signature": ""},
                {"type": "text", "text": "go"}]},
        ]})
        assistant = payload["messages"][0]
        self.assertEqual(assistant["reasoning_content"],
                         "step one step two")
        self.assertEqual(assistant["tool_calls"][0]["id"], "t1")
        self.assertNotIn("reasoning_content", payload["messages"][1])
        self.assertNotIn("opaque", json.dumps(payload))

    def test_reasoning_becomes_thinking_block_non_streaming(self):
        resp = self.mod.openai_to_anthropic({"choices": [{
            "message": {"reasoning_content": "because reasons",
                        "content": "answer"},
            "finish_reason": "stop"}]}, "deepseek/m")
        self.assertEqual(resp["content"][0],
                         {"type": "thinking",
                          "thinking": "because reasons", "signature": ""})
        self.assertEqual(resp["content"][1],
                         {"type": "text", "text": "answer"})
        # OpenRouter-style field name, and reasoning-only reply.
        resp = self.mod.openai_to_anthropic({"choices": [{
            "message": {"reasoning": "only thinking", "content": None},
            "finish_reason": "stop"}]}, "openrouter/m")
        self.assertEqual([b["type"] for b in resp["content"]],
                         ["thinking"])

    def test_streamed_reasoning_becomes_thinking_block(self):
        body = self._stream_body("m-stream-reasoning").decode()
        self.assertIn('"type": "thinking"', body)
        self.assertEqual(body.count('"type": "thinking_delta"'), 3)
        self.assertIn('"thinking": "thinking "', body)
        self.assertIn('"type": "signature_delta"', body)
        # Thinking block opens and closes before the text block.
        self.assertLess(body.index('"type": "thinking"'),
                        body.index('"type": "signature_delta"'))
        self.assertLess(body.index('"type": "signature_delta"'),
                        body.index('"text": "done"'))
        self.assertIn("message_stop", body)
        self.assertNotIn("event: error", body)

    # count_tokens estimate (day 6/30)
    def test_count_tokens_image_is_fixed_reserve_not_base64(self):
        # A ~400 KB base64 screenshot used to count as ~100k tokens
        # (len(json.dumps(req)) // 4), enough to trigger compaction on
        # an empty context. Image cost follows pixels, not bytes.
        req = {"model": "auto", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image", "source": {"type": "base64",
             "media_type": "image/png", "data": "A" * 400000}}]}]}
        estimate = self.mod.estimate_input_tokens(req)
        self.assertGreaterEqual(estimate, 1600)
        self.assertLess(estimate, 1700)
        # Same inside a tool result (screenshot returned by a tool).
        req["messages"] = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "image", "source": {"type": "base64",
                 "media_type": "image/png", "data": "A" * 400000}}]}]}]
        self.assertLess(self.mod.estimate_input_tokens(req), 1700)

    def test_count_tokens_weights_non_ascii_and_ignores_non_content(self):
        # CJK tokenises at roughly 1.4 chars/token, not 4: 400 CJK
        # chars must count far above the old chars/4 = 100, but below
        # the old json.dumps \uXXXX escape charge of 600.
        cjk = {"messages": [{"role": "user", "content": "漢" * 400}]}
        estimate = self.mod.estimate_input_tokens(cjk)
        self.assertGreater(estimate, 250)
        self.assertLess(estimate, 400)
        # Model name, max_tokens, metadata, cache markers, thinking
        # signatures, and redacted_thinking are not model input text.
        base = {"messages": [{"role": "user", "content": "hello world"}]}
        noisy = {"model": "some/very-long-model-name-here",
                 "max_tokens": 128000, "stream": True,
                 "metadata": {"user_id": "x" * 500},
                 "system": [{"type": "text", "text": "be brief",
                             "cache_control": {"type": "ephemeral"}}],
                 "messages": [
                     {"role": "assistant", "content": [
                         {"type": "thinking", "thinking": "hmm",
                          "signature": "S" * 5000},
                         {"type": "redacted_thinking", "data": "R" * 5000}]},
                     {"role": "user", "content": "hello world"}]}
        self.assertLess(self.mod.estimate_input_tokens(noisy),
                        self.mod.estimate_input_tokens(base) + 40)

    def test_count_tokens_endpoint_marks_estimate(self):
        status, headers, body = self.request(
            "POST", "/v1/messages/count_tokens",
            body={"model": "auto", "system": "you are helpful",
                  "tools": [{"name": "get_weather",
                             "description": "Get the weather",
                             "input_schema": {"type": "object",
                                              "properties": {
                                                  "city": {"type": "string"}}}}],
                  "messages": [{"role": "user", "content": "hi"}]},
            headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Switchyard-Estimated"), "true")
        tokens = json.loads(body)["input_tokens"]
        # System + tool definition + message framing, not just "hi".
        self.assertGreater(tokens, 20)
        self.assertLess(tokens, 200)
        status, _, _ = self.request(
            "POST", "/v1/messages/count_tokens",
            body={"messages": []})
        self.assertEqual(status, 401)

    def test_key_optional_providers_not_configured_by_default(self):
        # Kilo/Ollama work without a key, but a fresh install must not
        # report them as configured: /health and the banner claimed
        # providers the user never set up.
        mod = self.mod
        saved = {k: os.environ.pop(k, None) for k in
                 ("KILO_API_KEY", "KILO_BASE_URL", "OLLAMA_BASE_URL")}
        try:
            self.assertFalse(mod.is_configured("kilo"))
            self.assertFalse(mod.is_configured("ollama"))
            self.assertNotIn("kilo", mod.configured_providers())
            self.assertNotIn("ollama", mod.configured_providers())
            # Opting in via the chain counts...
            mod.FALLBACK_CHAIN = ["ollama/llama3.1"]
            self.assertTrue(mod.is_configured("ollama"))
            self.assertEqual(mod.candidates_for("auto"),
                             ["ollama/llama3.1"])
            # ...as does a saved key or a base-URL override.
            mod.FALLBACK_CHAIN = ["openrouter/m-good"]
            os.environ["KILO_API_KEY"] = "fake-kilo-key"
            self.assertTrue(mod.is_configured("kilo"))
            os.environ.pop("KILO_API_KEY")
            os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434/v1"
            self.assertTrue(mod.is_configured("ollama"))
        finally:
            for key, value in saved.items():
                os.environ.pop(key, None)
                if value is not None:
                    os.environ[key] = value

    def test_empty_chain_error_names_the_cause(self):
        # The old 503 always blamed a missing API key, even when the
        # chain itself was empty or misspelled and no key could fix it.
        mod = self.mod
        mod.FALLBACK_CHAIN = []
        with self.assertRaises(mod.UpstreamFailure) as ctx:
            mod.call_with_fallback("auto", {"messages": []})
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("FALLBACK_CHAIN is empty", ctx.exception.body)
        mod.FALLBACK_CHAIN = ["deepsek/deepseek-flash", "nonsense"]
        with self.assertRaises(mod.UpstreamFailure) as ctx:
            mod.call_with_fallback("auto", {"messages": []})
        self.assertIn("known provider", ctx.exception.body)
        self.assertIn("deepsek/deepseek-flash", ctx.exception.body)
        self.assertNotIn("saved API key", ctx.exception.body)
        # A valid chain with no keys still gets the key guidance, and
        # mentions the keyless options have to be enabled.
        saved = os.environ.pop("DEEPSEEK_API_KEY", None)
        try:
            mod.FALLBACK_CHAIN = ["deepseek/deepseek-flash"]
            with self.assertRaises(mod.UpstreamFailure) as ctx:
                mod.call_with_fallback("auto", {"messages": []})
            self.assertIn("saved API key", ctx.exception.body)
            self.assertIn("Kilo free models", ctx.exception.body)
        finally:
            if saved is not None:
                os.environ["DEEPSEEK_API_KEY"] = saved

    def test_claude_env_uses_gateway_key_and_strips_secrets(self):
        # The launcher must hand Claude Code the key the server
        # accepts (here the .env GATEWAY_API_KEY the test module was
        # loaded with), at the configured address — and none of the
        # provider keys that share this process's environment, since
        # Claude Code shell tools inherit it.
        mod = self.mod
        old_host, old_port = mod.HOST, mod.PORT
        mod.HOST, mod.PORT = "0.0.0.0", 9999
        try:
            env = mod.claude_env({
                "ANTHROPIC_API_KEY": "leftover-anthropic-key",
                "OPENROUTER_API_KEY": "fake-openrouter-key",
                "GATEWAY_API_KEY": TEST_KEY,
                "UNRELATED": "kept",
            })
        finally:
            mod.HOST, mod.PORT = old_host, old_port
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], TEST_KEY)
        # Wildcard bind is not a dial address.
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:9999")
        self.assertEqual(env["ANTHROPIC_MODEL"], "auto")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("OPENROUTER_API_KEY", env)
        self.assertNotIn("GATEWAY_API_KEY", env)
        self.assertEqual(env["UNRELATED"], "kept")

    def test_launch_claude_code_shim_args_and_missing(self):
        mod = self.mod
        calls = []

        class Done:
            returncode = 7

        def fake_runner(cmd, env=None):
            calls.append((cmd, env))
            return Done()

        # npm's Windows shim is a .cmd file, which CreateProcess
        # cannot run directly; it must go through cmd /c.
        rc = mod.launch_claude_code(
            ["-p", "hi"], runner=fake_runner,
            which=lambda name: r"C:\npm\claude.cmd", check_server=False)
        self.assertEqual(rc, 7)
        cmd, env = calls[0]
        self.assertEqual(cmd[1:], ["/c", r"C:\npm\claude.cmd", "-p", "hi"])
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], TEST_KEY)
        self.assertNotIn("OPENROUTER_API_KEY", env)
        # A plain executable is run as-is.
        rc = mod.launch_claude_code(
            [], runner=fake_runner,
            which=lambda name: "/usr/bin/claude", check_server=False)
        self.assertEqual(rc, 7)
        self.assertEqual(calls[1][0], ["/usr/bin/claude"])
        # No Claude Code on PATH: clear failure, nothing launched.
        rc = mod.launch_claude_code(
            [], runner=fake_runner, which=lambda name: None,
            check_server=False)
        self.assertEqual(rc, 127)
        self.assertEqual(len(calls), 2)

    def test_claude_code_bat_delegates_to_python_launcher(self):
        # Regression guard for the .env-key bug: the batch file must
        # not read .gateway_key itself or hardcode the port; server.py
        # --claude owns key/address resolution.
        with open(os.path.join(REPO, "claude-code.bat"),
                  encoding="utf-8") as fh:
            bat = fh.read()
        self.assertIn("server.py --claude", bat)
        self.assertNotIn("set /p", bat)
        self.assertNotIn("8787", bat)

    def test_setup_url_uses_server_host_and_port(self):
        # start.bat hardcoded 127.0.0.1:8787; the wizard URL must come
        # from the server's own HOST/PORT, with a wildcard bind mapped
        # back to loopback and an IPv6 literal bracketed.
        mod = self.mod
        old_host, old_port = mod.HOST, mod.PORT
        try:
            mod.HOST, mod.PORT = "127.0.0.1", 9999
            self.assertEqual(mod.setup_url(),
                             "http://127.0.0.1:9999/setup")
            mod.HOST = "0.0.0.0"
            self.assertEqual(mod.setup_url(),
                             "http://127.0.0.1:9999/setup")
            mod.HOST = "::1"
            self.assertEqual(mod.setup_url(),
                             "http://[::1]:9999/setup")
        finally:
            mod.HOST, mod.PORT = old_host, old_port

    def test_open_setup_page_never_raises(self):
        mod = self.mod
        opened = []
        self.assertTrue(mod.open_setup_page(
            opener=lambda url: opened.append(url) or True))
        self.assertEqual(opened, [mod.setup_url()])
        # No browser / browser error: warn and keep serving, never
        # take the gateway down with the browser.
        self.assertFalse(mod.open_setup_page(opener=lambda url: False))

        def boom(url):
            raise OSError("no browser")
        self.assertFalse(mod.open_setup_page(opener=boom))

    def test_should_open_setup_only_on_explicit_start(self):
        mod = self.mod
        self.assertTrue(mod.should_open_setup(["server.py", "--open-setup"]))
        self.assertFalse(mod.should_open_setup(["server.py"]))
        # A setup-save restart must not spawn another tab.
        self.assertFalse(mod.should_open_setup(
            ["server.py", "--open-setup", "--restarted"]))

    def test_start_bat_delegates_browser_open_to_server(self):
        # Regression guard for the browser-timing bug: start.bat must
        # not open the setup URL itself (it raced the server into a
        # connection-refused page) or hardcode the port.
        with open(os.path.join(REPO, "start.bat"),
                  encoding="utf-8") as fh:
            bat = fh.read()
        self.assertIn("server.py --open-setup", bat)
        self.assertNotIn('start "" http', bat)
        self.assertNotIn("8787", bat)
        # And in server.py the browser opens only after the socket is
        # bound/listening (GatewayServer construction) and before
        # serve_forever, in a thread so a blocking browser cannot
        # delay serving.
        with open(os.path.join(REPO, "server.py"),
                  encoding="utf-8") as fh:
            src = fh.read()
        main_src = src[src.index("def main():"):]
        self.assertLess(main_src.index("server = GatewayServer"),
                        main_src.index("target=open_setup_page"))
        self.assertLess(main_src.index("target=open_setup_page"),
                        main_src.index("server.serve_forever()"))

    # Logging: one safe sink, no query strings, no terminal escapes
    def test_log_line_scrubs_controls_redacts_and_caps(self):
        fake_key = "sk-" + "a" * 24
        buf = io.StringIO()
        old = sys.stderr
        sys.stderr = buf
        try:
            self.mod.log_line(
                "GET /x\x1b[31mred\nFORGED admin ok " + fake_key
                + " " + "y" * 2000)
        finally:
            sys.stderr = old
        out = buf.getvalue()
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)  # forged newline escaped
        self.assertNotIn("\x1b", out)  # no raw terminal escape
        self.assertIn("\\x1b", out)
        self.assertIn("\\x0aFORGED", out)
        self.assertNotIn(fake_key, out)
        self.assertIn("[redacted]", out)
        self.assertIn("...[truncated]", out)
        self.assertLess(len(lines[0]), 600)
        # Timestamp prefix (ISO date) so redirected logs are usable.
        self.assertEqual(lines[0][4], "-")
        self.assertEqual(lines[0][7], "-")

    def test_log_line_never_raises_on_broken_stderr(self):
        class Boom:
            def write(self, text):
                raise OSError("disk full")

            def flush(self):
                raise OSError("disk full")

        old = sys.stderr
        try:
            sys.stderr = Boom()
            self.mod.log_line("fallback: x/y failed (502)")
            sys.stderr = None  # e.g. Windows service, no console
            self.mod.log_line("fallback: x/y failed (502)")
        finally:
            sys.stderr = old

    def test_safe_log_path_strips_query_and_fragment(self):
        safe = self.mod.safe_log_path
        self.assertEqual(safe("/v1/models?api_key=secret"), "/v1/models")
        self.assertEqual(safe("/health#frag"), "/health")
        self.assertEqual(
            safe("http://127.0.0.1:8787/v1/models?token=secret"),
            "/v1/models")
        self.assertEqual(safe(""), "/")
        self.assertEqual(safe(None), "/")
        self.assertEqual(safe("//[::1"), "/")  # unparseable: no leak

    def test_access_log_has_status_but_never_query_string(self):
        buf = io.StringIO()
        old = sys.stderr
        sys.stderr = buf
        try:
            status, _, _ = self.request(
                "GET", "/health?api_key=query-secret-value-123")
            self.assertEqual(status, 200)
            status, _, _ = self.request(
                "GET", "/v1/models?token=query-secret-value-123")
            self.assertEqual(status, 401)
        finally:
            sys.stderr = old
        out = buf.getvalue()
        self.assertNotIn("query-secret-value-123", out)
        self.assertNotIn("api_key", out)
        self.assertIn("GET /health 200", out)
        self.assertIn("GET /v1/models 401", out)

    def _bad_port(self):
        os.environ["PORT"] = "-1"
        try:
            return self.mod._env_int("PORT", 8787, 1, 65535)
        finally:
            os.environ.pop("PORT", None)


if __name__ == "__main__":
    unittest.main()
