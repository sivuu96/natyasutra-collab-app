"""Token and rate-limit accounting for one run, taken from the model replies the proxy forwards.

For every model call it logs one `model_call` line: the model, the HTTP status, the time taken, the tokens the API
reported (input, cache write, cache read, output), and every `anthropic-ratelimit-*` header the API sent back. Those
headers carry the account's limit state (for a subscription, its 5-hour and weekly windows). At the end of the run it
logs one `run_usage` line with the totals.

Nothing here sees or logs the credential: it reads the request body only for the model name, and the reply's headers
and usage numbers. A refused call also logs the start of its error text, which never contains the credential.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("collab.usage")

ERROR_TEXT_LIMIT = 400


def model_of(body: bytes) -> str:
    """The model a request names, or "?" when the body is not the expected JSON."""
    try:
        value = json.loads(body).get("model")
    except (ValueError, AttributeError):
        return "?"
    return value if isinstance(value, str) else "?"


def limit_headers(headers: object) -> dict[str, str]:
    """The reply's rate-limit headers, and retry-after. Header names vary by plan, so every such header is kept."""
    items = headers.items() if hasattr(headers, "items") else []
    return {
        name.lower(): value
        for name, value in items
        if name.lower().startswith("anthropic-ratelimit") or name.lower() == "retry-after"
    }


@dataclass
class CallMeter:
    """Reads the usage numbers out of one reply while it streams through, without holding the whole reply."""

    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0
    _pending: bytes = b""
    _error: bytearray = field(default_factory=bytearray)

    def feed(self, chunk: bytes, *, failed: bool) -> None:
        if failed:
            if len(self._error) < ERROR_TEXT_LIMIT:
                self._error.extend(chunk[: ERROR_TEXT_LIMIT - len(self._error)])
            return
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        for line in lines:
            self._line(line.strip())
        if len(self._pending) > 1_000_000:  # one line this long carries no usage data worth keeping
            self._pending = b""

    def finish(self) -> None:
        if self._pending.strip():
            self._line(self._pending.strip())  # a reply that was not streamed is one JSON document
            self._pending = b""

    def error_text(self) -> str:
        return " ".join(self._error.decode("utf-8", "replace").split())[:ERROR_TEXT_LIMIT]

    def _line(self, line: bytes) -> None:
        if line.startswith(b"data:"):
            line = line[5:].strip()
        if b"usage" not in line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        usage = (event.get("message") or {}).get("usage") if event.get("type") == "message_start" else event.get("usage")
        if not isinstance(usage, dict):
            return
        # message_start carries the input side; message_delta carries the running output count.
        self.input = max(self.input, _int(usage.get("input_tokens")))
        self.cache_write = max(self.cache_write, _int(usage.get("cache_creation_input_tokens")))
        self.cache_read = max(self.cache_read, _int(usage.get("cache_read_input_tokens")))
        self.output = max(self.output, _int(usage.get("output_tokens")))


def _int(value: object) -> int:
    return value if isinstance(value, int) else 0


@dataclass
class RunUsage:
    """Totals for the run. The proxy may serve calls in parallel, so updates are locked."""

    calls: int = 0
    refused: int = 0
    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0
    largest_context: int = 0
    models: dict[str, int] = field(default_factory=dict)
    last_limits: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, *, model: str, status: int, started: float, meter: CallMeter, limits: dict[str, str]) -> None:
        context = meter.input + meter.cache_write + meter.cache_read
        with self._lock:
            self.calls += 1
            self.refused += status >= 400
            self.input += meter.input
            self.cache_write += meter.cache_write
            self.cache_read += meter.cache_read
            self.output += meter.output
            self.largest_context = max(self.largest_context, context)
            self.models[model] = self.models.get(model, 0) + 1
            if limits:
                self.last_limits = limits
            number = self.calls
        line = (
            "model_call n=%d model=%s status=%d ms=%d context=%d input=%d cache_write=%d cache_read=%d output=%d limits=%s"
        )
        args = (
            number,
            model,
            status,
            round((time.monotonic() - started) * 1000),
            context,
            meter.input,
            meter.cache_write,
            meter.cache_read,
            meter.output,
            json.dumps(limits, sort_keys=True),
        )
        if status >= 400:
            log.warning(line + " error=%s", *args, meter.error_text())
        else:
            log.info(line, *args)

    def summary(self) -> str:
        with self._lock:
            return (
                f"run_usage calls={self.calls} refused={self.refused} input={self.input} "
                f"cache_write={self.cache_write} cache_read={self.cache_read} output={self.output} "
                f"largest_context={self.largest_context} models={json.dumps(self.models, sort_keys=True)} "
                f"last_limits={json.dumps(self.last_limits, sort_keys=True)}"
            )


__all__ = ["CallMeter", "RunUsage", "limit_headers", "model_of"]
