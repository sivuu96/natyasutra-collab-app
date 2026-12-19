
"""Runtime tests: harness parsing, redaction, the subprocess contract, and the full run flow.

The Claude CLI is replaced by a small Python script that speaks the same stream-json format. No test calls
Anthropic, the hub, or Google Cloud.
"""

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from collab_runtime.harness import (
    ClaudeRunner,
    build_claude_args,
    parse_stream_line,
    redact,
)
from collab_runtime.hub import HubClient, HubError
from collab_runtime.main import (
    FAILURE_MESSAGE_LIMIT,
    NOT_SAVED_AFTER_FAILURE,
    SAVED_AFTER_FAILURE,
    TOO_LARGE_AFTER_FAILURE,
    TOO_LARGE_AFTER_REPLY,
    Config,
    run,
)
from collab_runtime.session_store import ArchiveError

API_KEY = "sk-ant-api03-TESTKEYVALUE12345"


class FakeHub:
    def __init__(self, *, refuse: str | None = None, context: dict[str, Any] | None = None) -> None:
        self.refuse = refuse
        self.context = context or {
            "invocation_id": "11111111-1111-1111-1111-111111111111",
            "prompt": "summarise the open decisions",
            "agent_handle": "claude",
            "harness": "claude_code",
            "runtime_token": "runtime-token",
            "runtime_expires_in": 900,
        }
        self.events: list[dict[str, Any]] = []
        self.exchanged: list[tuple[str, str]] = []

    def exchange(self, *, lease: str, execution_name: str) -> dict[str, Any]:
        self.exchanged.append((lease, execution_name))
        if self.refuse:
            raise HubError(401, self.refuse)
        return dict(self.context)

    def post_event(self, *, runtime_token: str, event: dict[str, Any]) -> None:
        assert runtime_token == "runtime-token"
        self.events.append(event)


def _write_fake_harness(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake_claude.py"
    script.write_text(body, encoding="utf-8")
    # Quoted, forward-slash paths so shlex.split works on Windows and Linux alike.
    return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'


SUCCESS_HARNESS = """
import json, os
key = os.environ.get("ANTHROPIC_API_KEY", "")
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Checking. key=" + key}]}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Done. " + key, "session_id": "sess-1"}), flush=True)
"""

ERROR_HARNESS = """
import json
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"}), flush=True)
"""

SILENT_HARNESS = """
import sys
sys.stderr.write("no json here")
"""

SLOW_HARNESS = """
import time
time.sleep(30)
"""

LONG_STDERR_HARNESS = """
import sys
sys.stderr.write("x" * 2000)
"""


def _config(binary: str, timeout: float = 20) -> Config:
    return Config(
        hub_base_url="https://hub.example",
        project_id="natyasutra-agents",
        anthropic_secret_name="anthropic-api-key",
        claude_model="claude-haiku-5-5",
        claude_binary=binary,
        timeout_seconds=timeout,
    )


def _identity(lease: str = "lease-secret-value") -> dict[str, str]:
    """The lease and execution name a run receives from the service request."""
    return {"lease": lease, "execution_name": "service/11111111-1111-1111-1111-111111111111/abc123"}


# ---- pure functions ---------------------------------------------------------------------------------


def test_redaction_removes_the_key_value_and_anything_shaped_like_a_key() -> None:
    text = f"value {API_KEY} and another sk-ant-zzzzzzzzzz"
    result = redact(text, API_KEY)
    assert API_KEY not in result
    assert "sk-ant-zzzzzzzzzz" not in result
    assert result.count("[redacted]") == 2


def test_stream_lines_are_parsed_and_junk_is_ignored() -> None:
    assistant = '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"},{"type":"tool_use"}]}}'
    result = '{"type":"result","subtype":"success","is_error":false,"result":"ok","session_id":"s"}'
    assert parse_stream_line(assistant).text == "hi"
    parsed = parse_stream_line(result)
    assert parsed.kind == "result" and not parsed.is_error
    assert parse_stream_line("not json").kind == "other"
    assert parse_stream_line("[1, 2]").kind == "other"


def test_claude_runs_with_shell_and_read_tools_and_the_prompt_last_before_format_flags() -> None:
    args = build_claude_args(["claude"], model="claude-haiku-5-5", prompt="hello", folder="/tmp/run-x/repo")
    assert args[:4] == ["claude", "--allowedTools", "Read(//tmp/run-x/repo/**)", "Glob(//tmp/run-x/repo/**)"]
    assert "Grep(//tmp/run-x/repo/**)" in args
    assert "Bash" in args
    assert "Edit" not in args and "Write" not in args  # the file tools are for write runs only
    assert args[args.index("--model") + 1] == "claude-haiku-5-5"
    assert args[args.index("-p") + 1] == "hello"


# ---- the subprocess contract ------------------------------------------------------------------------


def test_the_child_sees_a_placeholder_and_never_the_key(tmp_path: Path) -> None:
    emitted: list[str] = []
    outcome = ClaudeRunner(timeout_seconds=20).run(
        command=_split(_write_fake_harness(tmp_path, SUCCESS_HARNESS)),
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=emitted.append,
    )
    assert outcome.ok
    assert all(API_KEY not in text for text in emitted)
    assert API_KEY not in outcome.final_text
    assert any("held-by-runtime" in text for text in emitted)  # the CLI sees the placeholder, not the key


def test_a_harness_error_result_is_reported_as_a_failure(tmp_path: Path) -> None:
    outcome = ClaudeRunner(timeout_seconds=20).run(
        command=_split(_write_fake_harness(tmp_path, ERROR_HARNESS)),
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=lambda _t: None,
    )
    assert not outcome.ok
    assert outcome.error_code == "harness_error"


def test_a_harness_without_a_result_fails_with_its_stderr_tail(tmp_path: Path) -> None:
    outcome = ClaudeRunner(timeout_seconds=20).run(
        command=_split(_write_fake_harness(tmp_path, SILENT_HARNESS)),
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=lambda _t: None,
    )
    assert outcome.error_code == "no_result"
    assert "no json here" in (outcome.error_message or "")


def test_a_slow_harness_is_stopped_at_the_time_limit(tmp_path: Path) -> None:
    outcome = ClaudeRunner(timeout_seconds=1).run(
        command=_split(_write_fake_harness(tmp_path, SLOW_HARNESS)),
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=lambda _t: None,
    )
    assert outcome.error_code == "timeout"


def test_a_missing_binary_is_reported_not_raised(tmp_path: Path) -> None:
    outcome = ClaudeRunner(timeout_seconds=5).run(
        command=["/definitely/not/here/claude"],
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=lambda _t: None,
    )
    assert outcome.error_code == "harness_missing"


def _split(command: str) -> list[str]:
    import shlex

    return shlex.split(command)


# ---- the full run flow ------------------------------------------------------------------------------


def test_a_successful_run_reports_started_output_message_and_completed(tmp_path: Path) -> None:
    hub = FakeHub()
    code = run(
        _config(_write_fake_harness(tmp_path, SUCCESS_HARNESS)),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
    )

    assert code == 0
    types = [event["type"] for event in hub.events]
    assert types[0] == "started"
    assert types[-2:] == ["message", "completed"]
    assert [event["sequence"] for event in hub.events] == list(range(len(hub.events)))
    assert all(API_KEY not in str(event) for event in hub.events)


SESSION = "22222222-2222-2222-2222-222222222222"


class FakeStore:
    def __init__(self, *, fail_put: bool = False, too_large: bool = False) -> None:
        self.fail_put = fail_put
        self.too_large = too_large
        self.saved: list[str] = []

    def get(self, _session_id: str) -> bytes | None:
        return None

    def put(self, session_id: str, _data: bytes) -> None:
        if self.too_large:
            raise ArchiveError("session_too_large")
        if self.fail_put:
            raise RuntimeError("bucket unavailable")
        self.saved.append(session_id)


def _session_run(tmp_path: Path, harness: str, store: FakeStore, timeout: float = 20) -> tuple[int, FakeHub]:
    hub = FakeHub()
    hub.context["session_id"] = SESSION
    code = run(
        _config(_write_fake_harness(tmp_path, harness)),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=timeout),
        session_store=store,  # type: ignore[arg-type]
    )
    return code, hub


def test_a_completed_session_turn_saves_its_state(tmp_path: Path) -> None:
    store = FakeStore()
    code, hub = _session_run(tmp_path, SUCCESS_HARNESS, store)
    assert code == 0 and store.saved == [SESSION]
    assert hub.events[-1]["type"] == "completed"


def test_a_failed_session_turn_still_saves_its_state_and_reports_the_failure(tmp_path: Path) -> None:
    store = FakeStore()
    code, hub = _session_run(tmp_path, ERROR_HARNESS, store)
    assert code == 1 and store.saved == [SESSION]
    assert hub.events[-1]["type"] == "failed" and hub.events[-1]["code"] == "harness_error"


def test_a_timed_out_session_turn_still_saves_its_state(tmp_path: Path) -> None:
    store = FakeStore()
    code, hub = _session_run(tmp_path, SLOW_HARNESS, store, timeout=1)
    assert code == 1 and store.saved == [SESSION]
    assert hub.events[-1]["code"] == "timeout"
    # The message says the work was kept, so people know to continue rather than send the message again.
    assert hub.events[-1]["message"] == f"The run exceeded its time limit. {SAVED_AFTER_FAILURE}"


def test_a_failed_save_after_a_failed_turn_keeps_the_turns_own_failure(tmp_path: Path) -> None:
    code, hub = _session_run(tmp_path, ERROR_HARNESS, FakeStore(fail_put=True))
    assert code == 1
    assert hub.events[-1]["code"] == "harness_error"
    assert hub.events[-1]["message"].endswith(NOT_SAVED_AFTER_FAILURE)


def test_a_timed_out_turn_too_large_to_save_says_its_work_was_lost(tmp_path: Path) -> None:
    code, hub = _session_run(tmp_path, SLOW_HARNESS, FakeStore(too_large=True), timeout=1)
    assert code == 1
    assert hub.events[-1]["code"] == "timeout"
    assert hub.events[-1]["message"] == f"The run exceeded its time limit. {TOO_LARGE_AFTER_FAILURE}"


def test_a_completed_turn_too_large_to_save_fails_with_its_own_code(tmp_path: Path) -> None:
    code, hub = _session_run(tmp_path, SUCCESS_HARNESS, FakeStore(too_large=True))
    assert code == 1
    assert hub.events[-1]["type"] == "failed"
    assert hub.events[-1]["code"] == "session_too_large"
    assert hub.events[-1]["message"] == TOO_LARGE_AFTER_REPLY


def test_a_failure_message_with_its_note_fits_the_hubs_limit(tmp_path: Path) -> None:
    harness = _write_fake_harness(tmp_path, LONG_STDERR_HARNESS)
    hub = FakeHub()
    hub.context["session_id"] = SESSION
    code = run(
        _config(harness),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
        session_store=FakeStore(too_large=True),  # type: ignore[arg-type]
    )
    assert code == 1
    message = hub.events[-1]["message"]
    assert hub.events[-1]["code"] == "no_result"
    # 300 characters of the error's output and the longest note would be over the limit together.
    assert len(message) <= FAILURE_MESSAGE_LIMIT and message.endswith(TOO_LARGE_AFTER_FAILURE)


def test_a_refused_lease_stops_before_any_work(tmp_path: Path) -> None:
    hub = FakeHub(refuse="lease_expired")
    called: list[str] = []
    code = run(
        _config(_write_fake_harness(tmp_path, SUCCESS_HARNESS)),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: called.append("read") or API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
    )
    assert code == 3
    assert hub.events == []
    assert called == []  # no secret is read for a refused run


def test_a_missing_secret_fails_the_run_instead_of_running_without_a_key(tmp_path: Path) -> None:
    hub = FakeHub()

    def no_secret(_project: str, _name: str) -> str:
        raise RuntimeError("secret not found")

    code = run(
        _config(_write_fake_harness(tmp_path, SUCCESS_HARNESS)),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=no_secret,
        runner=ClaudeRunner(timeout_seconds=20),
    )
    assert code == 1
    assert hub.events[-1] == {
        "sequence": 1,
        "type": "failed",
        "code": "secret_unavailable",
        "message": hub.events[-1]["message"],
    }


def test_an_unsupported_harness_is_reported(tmp_path: Path) -> None:
    hub = FakeHub(context={"prompt": "x", "harness": "codex", "runtime_token": "runtime-token"})
    code = run(
        _config(_write_fake_harness(tmp_path, SUCCESS_HARNESS)),
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
    )
    assert code == 1
    assert hub.events[-1]["code"] == "unsupported_harness"


def test_missing_lease_is_a_configuration_error(tmp_path: Path) -> None:
    code = run(
        _config("claude"),
        lease="",
        execution_name="x",
        hub=FakeHub(),  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
    )
    assert code == 2


def test_hub_client_sends_the_lease_as_a_bearer_token_and_retries_server_errors() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"runtime_token": "t"})

    client = HubClient("https://hub.example", http=httpx.Client(transport=httpx.MockTransport(handler)), backoff=0)
    client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert len(calls) == 2
    assert calls[-1].headers["authorization"] == "Bearer t"


def test_hub_client_stops_retrying_on_a_refusal() -> None:
    client = HubClient(
        "https://hub.example",
        http=httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(409, json={"detail": "run_finished"}))
        ),
        backoff=0,
    )
    with pytest.raises(HubError) as error:
        client.post_event(runtime_token="t", event={"sequence": 0, "type": "output"})
    assert error.value.code == "run_finished"


SLOW_SUCCESS_HARNESS = """
import json, time
time.sleep(0.7)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s"}), flush=True)
"""

NOISY_HARNESS = """
import json, time
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}}), flush=True)
time.sleep(20)
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "never sent"}]}}), flush=True)
"""


class RunFinishedAfterFirstOutput(FakeHub):
    """Behaves like a hub that cancelled the run after its first output: every later event is refused."""

    def post_event(self, *, runtime_token: str, event: dict[str, Any]) -> None:
        if any(e["type"] == "output" for e in self.events):
            raise HubError(409, "run_finished")  # every event after the cancellation is refused
        super().post_event(runtime_token=runtime_token, event=event)


def test_heartbeats_and_progress_are_sent_while_the_agent_works(tmp_path: Path) -> None:
    hub = FakeHub()
    config = _config(_write_fake_harness(tmp_path, SLOW_SUCCESS_HARNESS))
    config = Config(**{**config.__dict__, "heartbeat_seconds": 0.05})
    code = run(
        config,
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=20),
    )
    assert code == 0
    types = [event["type"] for event in hub.events]
    assert "heartbeat" in types
    assert any(e["type"] == "progress" and e["text"] == "Running the agent" for e in hub.events)
    assert [e["sequence"] for e in hub.events] == sorted(e["sequence"] for e in hub.events)
    assert len({e["sequence"] for e in hub.events}) == len(hub.events)


def test_a_run_cancelled_on_the_hub_stops_the_agent_promptly(tmp_path: Path) -> None:
    import time

    hub = RunFinishedAfterFirstOutput()
    started = time.monotonic()
    config = _config(_write_fake_harness(tmp_path, NOISY_HARNESS))
    config = Config(**{**config.__dict__, "heartbeat_seconds": 0.2})
    code = run(
        config,
        **_identity(),
        hub=hub,  # type: ignore[arg-type]
        read_secret=lambda _p, _n: API_KEY,
        runner=ClaudeRunner(timeout_seconds=60),
    )
    assert code == 0
    assert time.monotonic() - started < 15  # the 20-second sleep was cut short
    assert all("never sent" not in str(e) for e in hub.events)


def test_a_long_reply_is_clipped_to_what_the_hub_accepts() -> None:
    from collab_runtime.reply_files import HUB_TEXT_LIMIT, clip

    assert clip("short") == "short"
    long_reply = "x" * (HUB_TEXT_LIMIT + 5000)
    clipped = clip(long_reply)
    assert len(clipped) <= HUB_TEXT_LIMIT
    assert clipped.endswith("cut short: it is longer than the 20,000 characters the chat can hold.]")


def test_a_hub_validation_error_names_the_fields_but_not_the_values() -> None:
    import httpx

    from collab_runtime.hub import _detail

    response = httpx.Response(
        422,
        json={"detail": [{"loc": ["body", "text"], "type": "string_too_long", "msg": "secret reply text"}]},
    )
    assert _detail(response) == "invalid:text(string_too_long)"
    assert "secret" not in _detail(response)


def test_a_turn_uses_the_model_the_hub_named_and_falls_back_to_the_default() -> None:
    from collab_runtime.main import _model_for

    config = _config("claude")
    assert _model_for({"model": "claude-opus-5-5"}, config) == "claude-opus-5-5"
    assert _model_for({}, config) == config.claude_model
    assert _model_for({"model": None}, config) == config.claude_model
    assert _model_for({"model": "--dangerously-skip-permissions"}, config) == config.claude_model
    assert _model_for({"model": 5}, config) == config.claude_model


def test_the_cli_init_line_names_the_model_it_started_with() -> None:
    from collab_runtime.harness import parse_stream_line

    init = parse_stream_line('{"type":"system","subtype":"init","model":"claude-opus-5-5","session_id":"s"}')
    assert (init.kind, init.text) == ("init", "claude-opus-5-5")
    assert parse_stream_line('{"type":"system","subtype":"init"}').kind == "other"
    assert parse_stream_line('{"type":"system","subtype":"hook"}').kind == "other"


def _client_for(statuses: list[httpx.Response]) -> tuple[HubClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return statuses[min(len(seen), len(statuses)) - 1]

    return HubClient("https://hub.example", http=httpx.Client(transport=httpx.MockTransport(handler)), backoff=0), seen


def _exchange(client: HubClient) -> dict[str, Any]:
    return client.exchange(lease="lease-secret-value", execution_name="service/x/abc")


def test_the_exchange_is_retried_when_the_edge_answers_instead_of_the_hub() -> None:
    client, seen = _client_for(
        [httpx.Response(502, text="<html>Bad gateway</html>"), httpx.Response(200, json={"runtime_token": "t"})]
    )
    assert _exchange(client) == {"runtime_token": "t"}
    assert len(seen) == 2
    assert seen[-1].headers["authorization"] == "Bearer lease-secret-value"


def test_the_exchange_is_retried_after_a_connection_error() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"runtime_token": "t"})

    client = HubClient("https://hub.example", http=httpx.Client(transport=httpx.MockTransport(handler)), backoff=0)
    assert _exchange(client) == {"runtime_token": "t"}
    assert len(attempts) == 2


def test_the_hub_refusing_a_lease_is_not_retried() -> None:
    client, seen = _client_for([httpx.Response(409, json={"detail": "lease_used"})])
    with pytest.raises(HubError) as refused:
        _exchange(client)
    assert refused.value.code == "lease_used" and len(seen) == 1


def test_an_exchange_that_keeps_failing_gives_up_as_hub_unreachable() -> None:
    from collab_runtime.hub import EXCHANGE_DELAYS

    client, seen = _client_for([httpx.Response(503)])
    with pytest.raises(HubError) as failed:
        _exchange(client)
    assert (failed.value.status_code, failed.value.code) == (503, "hub_unreachable")
    assert len(seen) == len(EXCHANGE_DELAYS) + 1


BACKGROUND_HARNESS = """
import json, subprocess, sys
# Like an agent leaving a dev server running: a child that outlives the harness, with its output detached.
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
open(sys.argv[1], "w").write(str(child.pid))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s"}), flush=True)
"""


def _running(pid: int) -> bool:
    """True while the process exists and is not a zombie waiting to be reaped."""
    status = Path(f"/proc/{pid}/status")
    try:
        return "\nState:\tZ" not in status.read_text()
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux process groups and /proc")
def test_programs_the_agent_left_running_are_stopped_when_the_run_ends(tmp_path: Path) -> None:
    import time

    pid_file = tmp_path / "child.pid"
    command = _split(_write_fake_harness(tmp_path, BACKGROUND_HARNESS)) + [pid_file.as_posix()]
    outcome = ClaudeRunner(timeout_seconds=20).run(
        command=command,
        api_key=API_KEY,
        base_url="http://127.0.0.1:9",
        workdir=str(tmp_path),
        emit_text=lambda _t: None,
    )
    assert outcome.ok
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while _running(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _running(child)


def test_a_403_that_is_not_the_hubs_own_answer_is_retried() -> None:
    client, seen = _client_for([httpx.Response(403, text="<html>Forbidden by edge</html>"), httpx.Response(200, json={})])
    client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert len(seen) == 2


def test_a_403_from_the_hub_with_a_code_is_not_retried_and_a_429_is() -> None:
    client, seen = _client_for([httpx.Response(403, json={"detail": "forbidden"})])
    with pytest.raises(HubError) as refused:
        client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert refused.value.code == "forbidden" and len(seen) == 1

    client, seen = _client_for([httpx.Response(429), httpx.Response(200, json={})])
    client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert len(seen) == 2


def test_an_expired_token_is_refused_at_once_and_the_unknown_reply_is_named() -> None:
    client, seen = _client_for([httpx.Response(401, json={"detail": "invalid_runtime_token"})])
    with pytest.raises(HubError) as refused:
        client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert refused.value.code == "invalid_runtime_token" and len(seen) == 1

    client, _ = _client_for([httpx.Response(403, text="Access\n denied")] * 3)
    with pytest.raises(HubError) as failed:
        client.post_event(runtime_token="t", event={"sequence": 0, "type": "started"})
    assert failed.value.code == "hub_unreachable"
