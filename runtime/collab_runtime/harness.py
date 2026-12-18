"""Runs the Claude Code CLI for one prompt and turns its stream-json output into hub events.

Security notes:
- The API key is given only to the child process environment. It is never written to disk or logged.
- Output is redacted for the key value and for anything shaped like an Anthropic key before it leaves the runtime.
- The child gets a minimal environment and its own working folder. Its file tools are limited to that folder; its shell is not (see docs/security.md).
"""

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from collab_runtime.model_proxy import OAUTH_PREFIX

ANTHROPIC_KEY_SHAPE =re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")
MAX_OUTPUT_BYTES = 1_000_000


def redact(text: str, api_key: str) -> str:
    if api_key:
        text = text.replace(api_key, "[redacted]")
    return ANTHROPIC_KEY_SHAPE.sub("[redacted]", text)


def tool_rules(folder: str, *, write: bool = False) -> list[str]:
    """Permission rules that confine the file and search tools to one folder.

    Without them, the tools reach any file the process can read. Tested on Linux with the pinned CLI: with these
    rules, reads and searches outside the folder are refused. The `//` prefix marks an absolute path. A write run
    also gets the edit and write tools, limited to the same folder.
    """
    scope = f"//{Path(folder).as_posix().lstrip('/')}/**"
    rules = [f"Read({scope})", f"Glob({scope})", f"Grep({scope})"]
    if write:
        rules += [f"Edit({scope})", f"Write({scope})"]
    return rules


def git_dir_denials(folder: str) -> list[str]:
    """Denies that stop a write run from changing git's own files. The push step reads them."""
    git_scope = f"//{Path(folder).as_posix().lstrip('/')}/.git/**"
    return [f"Edit({git_scope})", f"Write({git_scope})"]


def build_claude_args(
    binary: list[str],
    *,
    model: str,
    prompt: str,
    folder: str,
    write: bool = False,
    session_id: str | None = None,
    resume: bool = False,
) -> list[str]:
    # Tools confined to the folder, the prompt last, then the output format; plus an explicit model.
    args = [
        *binary,
        "--allowedTools",
        *tool_rules(folder, write=write),
        "Bash",  # shell commands: git, and anything else the agent needs. The folder rules above do not limit Bash.
    ]
    if write:
        args += ["--disallowedTools", *git_dir_denials(folder)]
    if session_id:
        # The CLI keeps the conversation under this ID. A later turn resumes it, from the restored session files.
        args += ["--resume", session_id] if resume else ["--session-id", session_id]
    return [
        *args,
        "--model",
        model,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
    ]



def child_env(home: str, base_url: str, *, oauth: bool = False) -> dict[str, str]:
    """The CLI's whole environment. It never holds the Anthropic credential: the runtime's proxy adds it.

    The placeholder tells the CLI which kind of sign-in to behave as. An API key placeholder makes it send API-key
    requests; an OAuth placeholder makes it send the headers a subscription token needs. Only one is ever set, because
    the CLI prefers an API key when both are present.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": home,
        "LANG": "C.UTF-8",
        "ANTHROPIC_BASE_URL": base_url,
    }
    env["CLAUDE_CODE_OAUTH_TOKEN" if oauth else "ANTHROPIC_API_KEY"] = "held-by-runtime"
    window = compact_window()
    if window:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = window
    return env


DEFAULT_COMPACT_WINDOW = "200000"


def compact_window() -> str | None:
    """The context size the CLI compacts against, from the service's AUTO_COMPACT_WINDOW.

    Without it the CLI uses the model's own window, which for some models is far larger, so a session's context (and
    the usage each call costs) keeps growing. Unset means 200,000 tokens; "auto" leaves the choice to the CLI. Anything
    that is not a whole number of tokens is ignored, and the default is used.
    """
    value = os.environ.get("AUTO_COMPACT_WINDOW", DEFAULT_COMPACT_WINDOW).strip()
    if value.lower() == "auto":
        return None
    return value if value.isdigit() and int(value) > 0 else DEFAULT_COMPACT_WINDOW


@dataclass
class RunOutcome:
    ok: bool
    final_text: str = ""
    error_code: str | None = None
    error_message: str | None = None
    emitted_bytes: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class ParsedLine:
    kind: str  # "text", "init", "result", or "other"
    text: str = ""
    is_error: bool = False


def parse_stream_line(line: str) -> ParsedLine:
    """Parse one stream-json line. Unknown or malformed lines are ignored, never fatal."""
    try:
        obj = json.loads(line)
    except ValueError:
        return ParsedLine("other")
    if not isinstance(obj, dict):
        return ParsedLine("other")
    if obj.get("type") == "system" and obj.get("subtype") == "init" and isinstance(obj.get("model"), str):
        return ParsedLine("init", text=obj["model"])  # the model the CLI actually started with
    if obj.get("type") == "assistant":
        blocks = (obj.get("message") or {}).get("content") or []
        texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        return ParsedLine("text", text="".join(texts))
    if obj.get("type") == "result":
        return ParsedLine(
            "result",
            text=str(obj.get("result") or ""),
            is_error=bool(obj.get("is_error")) or obj.get("subtype") not in (None, "success"),
        )
    return ParsedLine("other")


def stop_process_group(proc: subprocess.Popen[str]) -> None:
    """Stop the harness and everything it started, such as a dev server the agent left running in the background.
    The harness leads its own process group (start_new_session), so one signal reaches all of them. A program that
    moved itself into a new session (setsid) escapes this. On a system without process groups, only the harness."""
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the group is already empty
    if proc.poll() is None:
        proc.kill()


class ClaudeRunner:
    """Runs one harness process at a time. `terminate()` stops it from a signal handler."""

    def __init__(self, timeout_seconds: float) -> None:
        self._timeout = timeout_seconds
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._stopped_by_timeout = False
        self._stopped_by_request = False

    def terminate(self) -> None:
        with self._lock:
            self._stopped_by_request = True
            if self._proc is not None and self._proc.poll() is None:
                stop_process_group(self._proc)

    def run(
        self,
        *,
        command: list[str],
        api_key: str,
        base_url: str,
        workdir: str,
        emit_text: Callable[[str], None],
        cwd: str | None = None,
        on_model: Callable[[str], None] | None = None,
    ) -> RunOutcome:
        env = child_env(workdir, base_url, oauth=api_key.startswith(OAUTH_PREFIX))
        # stderr goes to a file, not a pipe: an unread pipe could fill up and stall the child.
        # Closed on every path below; a with-block would not cover the reads after the process ends.
        stderr_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")  # noqa: SIM115
        try:
            proc = subprocess.Popen(
                command,
                cwd=cwd or workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,  # its own process group, so the run can stop everything it started
            )
        except OSError as error:
            stderr_file.close()
            return RunOutcome(ok=False, error_code="harness_missing", error_message=type(error).__name__)

        with self._lock:
            self._proc = proc
            if self._stopped_by_request:
                stop_process_group(proc)
        timer = threading.Timer(self._timeout, self._on_timeout)
        timer.start()

        outcome = RunOutcome(ok=False)
        final: ParsedLine | None = None
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                parsed = parse_stream_line(raw.rstrip("\n"))
                if parsed.kind == "init":
                    if on_model is not None:
                        on_model(parsed.text)
                elif parsed.kind == "text" and parsed.text:
                    text = redact(parsed.text, api_key)
                    if outcome.emitted_bytes + len(text) > MAX_OUTPUT_BYTES:
                        if "output_truncated" not in outcome.notes:
                            outcome.notes.append("output_truncated")
                            emit_text("\n[output truncated: limit reached]")
                        continue
                    outcome.emitted_bytes += len(text)
                    emit_text(text)
                elif parsed.kind == "result":
                    final = parsed
            returncode = proc.wait()
        finally:
            timer.cancel()
            with self._lock:
                self._proc = None
                timed_out, requested = self._stopped_by_timeout, self._stopped_by_request
            # Always, even after a clean finish: background programs the agent started must not outlive the run,
            # because the next run may reuse this instance, its memory and its ports.
            stop_process_group(proc)

        stderr_file.seek(0)
        stderr_tail = redact(stderr_file.read()[-300:], api_key)
        stderr_file.close()
        if timed_out:
            return RunOutcome(ok=False, error_code="timeout", error_message="The run exceeded its time limit.")
        if requested:
            return RunOutcome(ok=False, error_code="terminated", error_message="The run was stopped.")
        if final is None:
            return RunOutcome(ok=False, error_code="no_result", error_message=stderr_tail or "no result from harness")
        if final.is_error or returncode != 0:
            return RunOutcome(ok=False, error_code="harness_error", error_message="The agent reported an error.")
        return RunOutcome(
            ok=True,
            final_text=redact(final.text, api_key),
            emitted_bytes=outcome.emitted_bytes,
            notes=outcome.notes,
        )

    def _on_timeout(self) -> None:
        with self._lock:
            self._stopped_by_timeout = True
            if self._proc is not None and self._proc.poll() is None:
                stop_process_group(self._proc)
