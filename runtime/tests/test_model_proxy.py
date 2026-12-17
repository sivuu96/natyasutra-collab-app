"""The model proxy: it adds the key, forwards only /v1/ paths, streams the reply back, and stops with the run."""

import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from collab_runtime.model_proxy import ModelProxy

KEY = "sk-ant-api03-PROXYKEY-98765432"
REPLY = b"event: message_start\ndata: {}\n\n"


class Upstream:
    """Stands in for the Anthropic API. Records what it was sent, and answers with a streamed body.

    Like the real API, it compresses the reply when the client accepts gzip.
    """

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        seen = self.seen

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                seen.append({"path": self.path, "headers": dict(self.headers), "body": self.rfile.read(length)})
                body = REPLY
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("request-id", "req_test")
                if "gzip" in self.headers.get("accept-encoding", ""):
                    body = gzip.compress(REPLY)
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def upstream() -> Any:
    server = Upstream()
    yield server
    server.close()


def test_the_proxy_adds_the_key_and_streams_the_reply(upstream: Upstream) -> None:
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        response = httpx.post(
            f"{proxy.url}/v1/messages",
            json={"model": "claude-haiku-5-5", "stream": True},
            headers={
                "x-api-key": "held-by-runtime",
                "authorization": "Bearer cli-own-token",
                "anthropic-version": "2023-06-01",
            },
        )

    assert response.status_code == 200
    assert response.text == REPLY.decode()
    sent = upstream.seen[0]
    assert sent["path"] == "/v1/messages"
    assert sent["headers"]["x-api-key"] == KEY  # the real key was added by the proxy
    assert "authorization" not in {name.lower() for name in sent["headers"]}  # the CLI's own token is not passed on
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert b"claude-haiku-5-5" in sent["body"]


def test_a_compressed_reply_is_returned_as_plain_text(upstream: Upstream) -> None:
    """Regression: httpx asks for gzip by default. The proxy asks for plain text, or the CLI would read binary data."""
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        response = httpx.post(f"{proxy.url}/v1/messages", json={"stream": True})
    assert response.text == REPLY.decode()
    assert "gzip" not in response.headers.get("content-encoding", "")
    assert upstream.seen[0]["headers"]["accept-encoding"] == "identity"


def test_the_key_is_not_sent_back_to_the_client(upstream: Upstream) -> None:
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        response = httpx.post(f"{proxy.url}/v1/messages", json={"stream": True})
    assert KEY not in response.text
    assert all(KEY not in value for value in response.headers.values())


def test_only_v1_paths_are_forwarded(upstream: Upstream) -> None:
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        response = httpx.post(f"{proxy.url}/admin/anything", json={})
    assert response.status_code == 404
    assert upstream.seen == []


def test_an_unreachable_upstream_gives_a_plain_error_without_details(upstream: Upstream) -> None:
    upstream.close()  # nothing is listening any more
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        response = httpx.post(f"{proxy.url}/v1/messages", json={})
    assert response.status_code == 502
    assert KEY not in response.text


def test_the_proxy_stops_when_the_run_ends(upstream: Upstream) -> None:
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        url = proxy.url
    with pytest.raises(httpx.TransportError):  # refused, or timed out on some platforms
        httpx.post(f"{url}/v1/messages", json={}, timeout=2)


OAUTH_TOKEN = "sk-ant-oat01-SUBSCRIPTIONTOKEN-12345678"


def test_a_subscription_token_is_sent_as_a_bearer_token_with_the_oauth_capability(upstream: Upstream) -> None:
    with ModelProxy(OAUTH_TOKEN, upstream=upstream.url) as proxy:
        assert proxy.oauth
        httpx.post(
            f"{proxy.url}/v1/messages",
            json={"stream": True},
            headers={
                "authorization": "Bearer held-by-runtime",
                "x-api-key": "held-by-runtime",
                "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14",
            },
        )

    sent = {name.lower(): value for name, value in upstream.seen[0]["headers"].items()}
    assert sent["authorization"] == f"Bearer {OAUTH_TOKEN}"
    assert "x-api-key" not in sent
    assert sent["anthropic-beta"].split(",") == [
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "oauth-2025-04-20",
    ]


def test_the_oauth_capability_is_not_listed_twice(upstream: Upstream) -> None:
    with ModelProxy(OAUTH_TOKEN, upstream=upstream.url) as proxy:
        httpx.post(f"{proxy.url}/v1/messages", json={}, headers={"anthropic-beta": "oauth-2025-04-20"})

    sent = {name.lower(): value for name, value in upstream.seen[0]["headers"].items()}
    assert sent["anthropic-beta"] == "oauth-2025-04-20"


def test_an_api_key_is_not_treated_as_a_subscription_token(upstream: Upstream) -> None:
    with ModelProxy(KEY, upstream=upstream.url) as proxy:
        assert not proxy.oauth
        httpx.post(f"{proxy.url}/v1/messages", json={}, headers={"anthropic-beta": "claude-code-20250219"})

    sent = {name.lower(): value for name, value in upstream.seen[0]["headers"].items()}
    assert sent["x-api-key"] == KEY
    assert "authorization" not in sent
    assert sent["anthropic-beta"] == "claude-code-20250219"


def test_the_cli_gets_a_placeholder_for_whichever_sign_in_is_used() -> None:
    from collab_runtime.harness import child_env

    key_env = child_env("/home", "http://127.0.0.1:1")
    oauth_env = child_env("/home", "http://127.0.0.1:1", oauth=True)

    assert key_env["ANTHROPIC_API_KEY"] == "held-by-runtime" and "CLAUDE_CODE_OAUTH_TOKEN" not in key_env
    assert oauth_env["CLAUDE_CODE_OAUTH_TOKEN"] == "held-by-runtime" and "ANTHROPIC_API_KEY" not in oauth_env


@pytest.mark.parametrize(
    ("setting", "expected"),
    [(None, "200000"), ("150000", "150000"), ("auto", None), ("AUTO", None), ("200k", "200000"), ("-5", "200000")],
)
def test_the_cli_compacts_against_the_configured_window(
    monkeypatch: pytest.MonkeyPatch, setting: str | None, expected: str | None
) -> None:
    from collab_runtime.harness import child_env

    if setting is None:
        monkeypatch.delenv("AUTO_COMPACT_WINDOW", raising=False)
    else:
        monkeypatch.setenv("AUTO_COMPACT_WINDOW", setting)
    assert child_env("/home", "http://127.0.0.1:1").get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == expected
