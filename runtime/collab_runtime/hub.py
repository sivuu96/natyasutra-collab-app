"""Client for the hub's internal execution endpoints. Only the run lease or runtime token is ever sent."""

import logging
import time
from typing import Any

import httpx

log = logging.getLogger("collab.hub")

EXCHANGE_PATH = "/api/v1/internal/executions/exchange"
EVENTS_PATH = "/api/v1/internal/executions/events"
# Seconds to wait before each retry of the lease exchange, at the default backoff: about 90 seconds in all.
EXCHANGE_DELAYS = (2.0, 4.0, 8.0, 16.0, 30.0, 30.0)


class HubError(Exception):
    """The hub refused a request. `code` is the hub's detail code, such as lease_expired."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(f"hub refused: HTTP {status_code} {code}")
        self.status_code = status_code
        self.code = code


class HubClient:
    def __init__(self, base_url: str, *, http: httpx.Client | None = None, retries: int = 3, backoff: float = 2.0):
        self._base = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=httpx.Timeout(20.0))
        self._retries = retries
        self._backoff = backoff

    def exchange(self, *, lease: str, execution_name: str) -> dict[str, Any]:
        """Trade the lease for the run's context. A transient failure, such as the edge answering while the hub
        redeploys, is retried for about a minute and a half, well inside the lease's 10 minutes. If the hub did use
        the lease before its answer was lost, the retry is refused with lease_used, the same end as no retry."""
        last: Exception | None = None
        for attempt, delay in enumerate((*EXCHANGE_DELAYS, None)):
            try:
                response = self._http.post(
                    self._base + EXCHANGE_PATH,
                    json={"execution_name": execution_name},
                    headers={"Authorization": f"Bearer {lease}"},
                )
            except httpx.TransportError as error:
                last = error
            else:
                if response.status_code == 200:
                    return dict(response.json())
                code = _detail(response)
                if not _transient(response.status_code, code):
                    raise HubError(response.status_code, code)
                last = HubError(response.status_code, code)
            if delay is None:
                break
            log.warning("lease exchange failed (try %d), retrying: %s", attempt + 1, last)
            time.sleep(delay * self._backoff / 2.0)
        log.error("lease exchange failed after %d tries: %s", len(EXCHANGE_DELAYS) + 1, last)
        raise HubError(503, "hub_unreachable") from last

    def post_event(self, *, runtime_token: str, event: dict[str, Any]) -> None:
        """Send one event. Transient failures are retried; the sequence number makes retries safe."""
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = self._http.post(
                    self._base + EVENTS_PATH,
                    json=event,
                    headers={"Authorization": f"Bearer {runtime_token}"},
                )
            except httpx.HTTPError as error:
                last = error
            else:
                if response.status_code < 400:
                    return
                code = _detail(response)
                if not _transient(response.status_code, code):
                    raise HubError(response.status_code, code)
                last = HubError(response.status_code, code)
            time.sleep(self._backoff * (attempt + 1))
        log.error("event not delivered after %d tries: %s", self._retries, last)
        raise HubError(503, "hub_unreachable") from last


def _transient(status: int, code: str) -> bool:
    """A failure worth retrying. A server error, a timeout or a rate limit, and a 403 that did not come from the hub
    itself (the hub always answers with a JSON code; a proxy or edge in front of it does not)."""
    if status >= 500 or status in (408, 429):
        return True
    return status == 403 and code.startswith("non_json")


def _detail(response: httpx.Response) -> str:
    """The hub's reason. For a validation error, the field names and error types, never the values."""
    try:
        detail = response.json().get("detail")
    except ValueError:
        # Not the hub's own answer. A short, single-line start of it, so a log shows what answered.
        return "non_json:" + " ".join(response.text.split())[:60]
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        parts = []
        for item in detail[:5]:
            if isinstance(item, dict):
                loc = [str(part) for part in item.get("loc", []) if part not in ("body",)]
                parts.append(f"{'.'.join(loc) or '?'}({item.get('type', '?')})")
        if parts:
            return ("invalid:" + ",".join(parts))[:200]
    return "unknown"
