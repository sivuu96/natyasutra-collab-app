"""Usage logging: tokens and rate-limit state per model call, and totals per run. The credential is never logged."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from collab_runtime.model_proxy import ModelProxy
from collab_runtime.usage_log import CallMeter

TOKEN = "sk-ant-oat01-SUBSCRIPTIONTOKEN-USAGE-1234"
STREAM = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"model":"claude-opus-5-5","usage":{"input_tokens":3,'
    b'"cache_creation_input_tokens":1200,"cache_read_input_tokens":130000,"output_tokens":1}}}\n\n'
    b"event: content_block_delta\n"
    b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}\n\n'
    b"event: message_delta\n"
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":512}}\n\n'
)
LIMITED = b'{"type":"error","error":{"type":"rate_limit_error","message":"5-hour limit reached"}}'


class Upstream:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                # Sent in small pieces, so usage lines are split across chunks as on the real network.
                for start in range(0, len(body), 37):
                    self.wfile.write(body[start : start + 37])
                    self.wfile.flush()

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _call(upstream: Upstream) -> ModelProxy:
    with ModelProxy(TOKEN, upstream=upstream.url) as proxy:
        httpx.post(f"{proxy.url}/v1/messages?beta=true", json={"model": "claude-opus-5-5", "stream": True})
    return proxy


def test_a_streamed_reply_logs_its_tokens_and_the_limit_headers(caplog: Any) -> None:
    upstream = Upstream(
        200,
        STREAM,
        {
            "Content-Type": "text/event-stream",
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
            "anthropic-ratelimit-unified-status": "allowed",
            "request-id": "req_1",
        },
    )
    try:
        with caplog.at_level(logging.INFO, logger="collab.usage"):
            proxy = _call(upstream)
    finally:
        upstream.close()

    call = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("model_call"))
    assert "model=claude-opus-5-5 status=200" in call
    assert "context=131203 input=3 cache_write=1200 cache_read=130000 output=512" in call
    assert '"anthropic-ratelimit-unified-5h-utilization": "0.42"' in call
    assert "request-id" not in call  # only rate-limit headers are kept
    summary = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("run_usage"))
    assert "calls=1 refused=0" in summary and "largest_context=131203" in summary
    assert proxy.usage.output == 512
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


def test_a_refused_call_logs_the_error_text_and_retry_after(caplog: Any) -> None:
    upstream = Upstream(429, LIMITED, {"Content-Type": "application/json", "retry-after": "1800"})
    try:
        with caplog.at_level(logging.INFO, logger="collab.usage"):
            proxy = _call(upstream)
    finally:
        upstream.close()

    refused = next(r for r in caplog.records if r.getMessage().startswith("model_call"))
    assert refused.levelno == logging.WARNING
    assert "status=429" in refused.getMessage()
    assert '"retry-after": "1800"' in refused.getMessage()
    assert "5-hour limit reached" in refused.getMessage()
    assert proxy.usage.refused == 1
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


def test_a_reply_that_is_not_streamed_is_read_too() -> None:
    meter = CallMeter()
    body = json.dumps({"type": "message", "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 7}})
    meter.feed(body.encode(), failed=False)
    meter.finish()
    assert (meter.input, meter.cache_read, meter.output) == (10, 90, 7)


@pytest.mark.parametrize("junk", [b"not json\n", b"data: {broken\n", b'data: {"usage": 5}\n'])
def test_odd_lines_are_ignored(junk: bytes) -> None:
    meter = CallMeter()
    meter.feed(junk, failed=False)
    meter.finish()
    assert (meter.input, meter.output) == (0, 0)
