"""Agent run logic. The warm-instance service (service.py) calls run() once per invocation.

Flow: exchange the run lease -> read the API key from Secret Manager -> run the harness in an empty workspace
-> report events to the hub. The lease arrives in the request and is used once.
"""

import logging
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from collab_runtime import workspace
from collab_runtime.github import GitHubError, clone_repository, installation_token
from collab_runtime.harness import ClaudeRunner, build_claude_args
from collab_runtime.hub import HubClient, HubError
from collab_runtime.model_proxy import ModelProxy
from collab_runtime.publish import (
    PROTECTED_REFS,
    PublishError,
    configure_push,
    forget_push_credential,
    write_instructions,
)
from collab_runtime.reply_files import (
    HUB_TEXT_LIMIT,
    INSTRUCTIONS,
    clip,
    extract_reply_files,
)
from collab_runtime.session_store import (
    SESSION_ID,
    ArchiveError,
    SessionStore,
    pack,
    unpack,
)

log = logging.getLogger("collab.runtime")

SUPPORTED_HARNESSES = {"claude_code"}

FAILURE_MESSAGE_LIMIT = 500  # the hub's limit on a failed event's message

# What a failed turn's message adds about its work, so people know whether to continue or to send it again.
SAVED_AFTER_FAILURE = "The work so far is saved: send a message such as 'continue' to carry on from there."
TOO_LARGE_AFTER_FAILURE = (
    "Its work could not be saved because the session's files are over the size limit, so the next message starts "
    "from the previous reply. Ask the agent to delete large files it does not need, such as screenshots."
)
NOT_SAVED_AFTER_FAILURE = "Its work could not be saved, so the next message starts from the previous reply."
TOO_LARGE_AFTER_REPLY = (
    "The reply could not be saved because the session's files are over the size limit, so it is not kept. Ask the "
    "agent to delete large files it does not need, such as screenshots, then send the message again."
)

# Timing is logged as milliseconds since the run began. Each run sets its own start when it begins.
_RUN_START: ContextVar[float] = ContextVar("run_start", default=0.0)


def _mark(stage: str) -> None:
    log.info("timing stage=%s ms=%d", stage, round((time.monotonic() - _RUN_START.get()) * 1000))


@dataclass(frozen=True)
class Config:
    hub_base_url: str
    project_id: str
    anthropic_secret_name: str
    claude_model: str
    claude_binary: str
    timeout_seconds: float
    github_key_secret_name: str = "github-app-key"
    heartbeat_seconds: float = 30.0
    github_app_id: str | None = None
    github_installation_id: str | None = None
    session_bucket: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Config":
        return cls(
            hub_base_url=env["HUB_BASE_URL"],
            project_id=env.get("GCP_PROJECT_ID", "natyasutra-agents"),
            anthropic_secret_name=env.get("ANTHROPIC_SECRET_NAME", "anthropic-api-key"),
            claude_model=env.get("CLAUDE_MODEL", "claude-haiku-5-5"),
            claude_binary=env.get("CLAUDE_BINARY", "claude"),
            timeout_seconds=float(env.get("RUN_TIMEOUT_SECONDS", "1500")),
            github_key_secret_name=env.get("GITHUB_KEY_SECRET_NAME", "github-app-key"),
            heartbeat_seconds=float(env.get("HEARTBEAT_SECONDS", "30")),
            github_app_id=env.get("GITHUB_APP_ID") or None,
            github_installation_id=env.get("GITHUB_INSTALLATION_ID") or None,
            session_bucket=env.get("SESSION_BUCKET") or None,
        )


class Sequencer:
    """Monotonic event numbers. The hub rejects nothing for a repeat, so a retried event is harmless."""

    def __init__(self, hub: HubClient, runtime_token: str) -> None:
        self._hub = hub
        self._token = runtime_token
        self._next = 0
        self._lock = threading.Lock()

    def send(self, event_type: str, **fields: object) -> None:
        # The lock keeps sequence numbers unique and in order when the heartbeat thread also sends.
        with self._lock:
            event = {"sequence": self._next, "type": event_type, **{k: v for k, v in fields.items() if v is not None}}
            self._hub.post_event(runtime_token=self._token, event=event)
            self._next += 1


class Heartbeat:
    """Sends a liveness event on an interval, so the hub can tell a quiet run from a dead one."""

    def __init__(self, sequencer: Sequencer, interval: float, on_finished: Callable[[], None]) -> None:
        self._sequencer = sequencer
        self._interval = interval
        self._on_finished = on_finished
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._sequencer.send("heartbeat")
            except HubError as error:
                if error.code == "run_finished":
                    self._on_finished()  # the hub ended the run: stop the agent, report nothing further
                    return
                log.warning("heartbeat not delivered: %s", error.code)


def run(
    config: Config,
    *,
    hub: HubClient,
    read_secret: Callable[[str, str], str],
    runner: ClaudeRunner,
    prepare_repo: Callable[[str, str, str], bool | None] | None = None,
    write_token: Callable[[str], str] | None = None,
    session_store: SessionStore | None = None,
    lease: str,
    execution_name: str,
) -> int:
    """Run one invocation. Returns the process exit code. Every outcome is reported to the hub first."""
    _RUN_START.set(time.monotonic())
    if not lease or not execution_name:
        log.error("missing run lease or execution name")
        return 2

    _mark("start")
    try:
        context = hub.exchange(lease=lease, execution_name=execution_name)
        _mark("exchanged")
    except HubError as error:
        log.error("lease exchange refused: %s", error.code)
        return 3  # no runtime token exists, so the run cannot be reported; the hub's run timeout handles it

    sequencer = Sequencer(hub, context["runtime_token"])
    finished = threading.Event()

    def stop_agent() -> None:
        finished.set()
        runner.terminate()

    heartbeat = Heartbeat(sequencer, config.heartbeat_seconds, on_finished=stop_agent)
    heartbeat.start()
    try:
        return _report_run(
            config, context, sequencer, hub, read_secret, runner, prepare_repo, finished, write_token, session_store
        )
    finally:
        heartbeat.stop()


MODEL_NAME = re.compile(r"^claude-[a-z0-9][a-z0-9.\-]{1,60}$")


def _model_for(context: dict[str, Any], config: Config) -> str:
    """The model this turn asked for. The hub checks it against its list; here only its shape is checked again.
    A turn that names none, or an odd value, uses the service's default."""
    chosen = context.get("model")
    if isinstance(chosen, str) and MODEL_NAME.match(chosen):
        return chosen
    return config.claude_model


def _send_workspace(sequencer: Sequencer, folder: str, before: workspace.Scan) -> None:
    """Send the folder's summary for this turn. It is for display only: if it cannot be built or stored, the turn still completes."""
    try:
        fields = workspace.summary(folder, before)
    except Exception as error:  # noqa: BLE001 - a failed summary must not fail the turn
        log.error("workspace summary failed: %s", type(error).__name__)
        return
    try:
        sequencer.send("workspace", **fields)
    except HubError as error:
        if error.code == "run_finished":
            raise
        log.warning("workspace summary not stored: HTTP %s", error.status_code)


@contextmanager
def _workspace(session_id: str | None) -> Iterator[str]:
    """The run's folder. A session always works in the same folder, so the CLI keeps one project folder for it.

    The folder is removed when the run ends, so the only copy left is the saved state. Runs with no session get a fresh
    temporary folder, as before.
    """
    if session_id and SESSION_ID.match(session_id):
        path = os.path.join(tempfile.gettempdir(), "natyasutra-sessions", session_id)
        shutil.rmtree(path, ignore_errors=True)  # a leftover from an earlier run on this instance
        os.makedirs(path)
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)
    else:
        with tempfile.TemporaryDirectory(prefix="run-") as workdir:
            yield workdir


def _report_run(
    config: Config,
    context: dict[str, Any],
    sequencer: Sequencer,
    hub: HubClient,
    read_secret: Callable[[str, str], str],
    runner: ClaudeRunner,
    prepare_repo: Callable[[str, str, str], bool | None] | None,
    run_finished: threading.Event,
    write_token: Callable[[str], str] | None = None,
    session_store: SessionStore | None = None,
) -> int:
    """Work the run and report every step. Returns the exit code."""
    try:
        sequencer.send("started")
        if context.get("harness") not in SUPPORTED_HARNESSES:
            sequencer.send("failed", code="unsupported_harness", message="This agent type is not available yet.")
            return 1

        try:
            api_key = read_secret(config.project_id, config.anthropic_secret_name)
            _mark("secret_read")
        except Exception as error:  # noqa: BLE001 - any failure must fail the run; it never runs without a key
            log.error("secret unavailable: %s", type(error).__name__)
            sequencer.send("failed", code="secret_unavailable", message="The agent's credentials are unavailable.")
            return 1

        repository = context.get("repository")
        ref = context.get("ref") or "main"
        # A flagged agent may change its clone. It pushes only when the message asks for it with the trigger.
        can_write = bool(context.get("can_write")) and bool(repository) and write_token is not None
        # The hub decides this from the current message only; the prompt also holds earlier turns of a session.
        push_requested = can_write and bool(context.get("push_requested"))
        push_allowed = False
        # A session turn restores its saved state when there is one. Without it, the transcript in the prompt is the
        # only memory, as before the saved state existed.
        session_id = context.get("session_id") or None
        archive: bytes | None = None
        if session_id and session_store is not None:
            try:
                archive = session_store.get(session_id)
            except Exception as error:  # noqa: BLE001 - without the saved state the turn cannot continue
                log.error("session state unavailable: %s", type(error).__name__)
                sequencer.send("failed", code="session_state_unavailable", message="The conversation's saved state could not be loaded.")
                return 1
        resume = archive is not None
        base_prompt = (context.get("message") or context["prompt"]) if resume else context["prompt"]

        summary_dir: str | None = None  # the repository folder a session's summary is taken from
        baseline: workspace.Scan | None = None
        failure_note = ""  # added to a failed turn's message: whether the turn's work was kept
        with _workspace(session_id) as workdir:
            home_dir = os.path.join(workdir, "home")
            os.makedirs(home_dir, exist_ok=True)
            if archive is not None:
                try:
                    unpack(archive, workdir)
                except ArchiveError as error:
                    log.error("session state refused: %s", error.code)
                    sequencer.send("failed", code="session_state_invalid", message="The conversation's saved state could not be used.")
                    return 1
                _mark("session_restored")
            cwd = workdir
            if repository:
                if prepare_repo is None:
                    sequencer.send("failed", code="repo_unavailable", message="Repository access is not configured.")
                    return 1
                repo_dir = os.path.join(workdir, "repo")
                sequencer.send("progress", text=f"Preparing the repository {repository}")
                try:
                    if resume and os.path.isdir(repo_dir):
                        # The saved repository is the session's own working copy. Its older push credential is dropped.
                        forget_push_credential(repo_dir)
                        has_files = True
                    else:
                        has_files = prepare_repo(repository, ref, repo_dir)
                    _mark("repo_ready")
                except GitHubError as error:
                    # The detail is git's own message, already scrubbed of the token. Logged for operators and
                    # shortened for the channel, so people can see why a run stopped.
                    detail = " ".join((error.message or "").split())[:200]
                    log.error("repository preparation failed: %s %s", error.code, detail)
                    reason = f": {detail}" if detail else ""
                    sequencer.send(
                        "failed",
                        code=error.code,
                        message=f"The repository could not be prepared ({error.code}){reason}",
                    )
                    return 1
                if has_files is False:
                    # An empty repository: there is nothing to read. Say so to the agent, so it answers plainly.
                    os.makedirs(repo_dir, exist_ok=True)
                    prompt = (
                        f"The repository {repository} has no commits yet, so there are no files to read. "
                        "Tell the user that. Do not invent code or file contents.\n\n" + base_prompt
                    )
                else:
                    prompt = base_prompt
                    if push_requested:
                        push_allowed = _enable_push(repo_dir, repository, ref, write_token)
                if session_id:
                    summary_dir = repo_dir
                cwd = repo_dir
            else:
                prompt = base_prompt
            command = build_claude_args(
                shlex.split(config.claude_binary),
                model=_model_for(context, config),
                prompt=INSTRUCTIONS
                + "\n\n"
                + (write_instructions(ref, push_allowed=push_allowed, push_requested=push_requested) + "\n\n" if can_write else "")
                + prompt,
                folder=cwd,
                write=can_write,
                session_id=session_id,
                resume=resume,
            )

            first_output = [True]

            def emit(text: str) -> None:
                if run_finished.is_set():
                    return
                if first_output[0]:
                    first_output[0] = False
                    _mark("first_output")
                try:
                    # The hub takes at most HUB_TEXT_LIMIT characters per event, and one assistant message can be longer.
                    for start in range(0, len(text), HUB_TEXT_LIMIT):
                        sequencer.send("output", text=text[start : start + HUB_TEXT_LIMIT])
                except HubError as error:
                    if error.code != "run_finished":
                        raise
                    # The run was cancelled or timed out on the hub. Stop the agent; nothing else to report.
                    run_finished.set()
                    runner.terminate()

            def report_model(model_used: str) -> None:
                """Tell the hub which model the CLI actually started with. Display only: a failure never fails the turn."""
                log.info("agent model=%s", model_used[:60])
                if run_finished.is_set():
                    return
                try:
                    sequencer.send("model", text=model_used[:60])
                except HubError as error:
                    if error.code == "run_finished":
                        run_finished.set()
                        runner.terminate()
                    else:
                        log.warning("model not reported: HTTP %s", error.status_code)

            sequencer.send("progress", text="Running the agent")
            if summary_dir is not None:
                baseline = workspace.scan(summary_dir)  # what the folder held before this turn
            _mark("agent_started")
            # The key stays in this process: the proxy adds it to each request, and the CLI only sees the proxy.
            with ModelProxy(api_key) as proxy:
                outcome = runner.run(
                    command=command,
                    api_key=api_key,
                    base_url=proxy.url,
                    workdir=home_dir,  # the CLI's home: its session files live here, so they can be saved
                    cwd=cwd,
                    emit_text=emit,
                    on_model=report_model,
                )
            _mark("agent_finished")
            if session_id and session_store is not None and (not outcome.ok or run_finished.is_set()):
                # A turn that failed, timed out or was cancelled keeps what the agent did, so the next message can
                # continue from there. The turn's own failure is what gets reported; the message says whether its
                # work was kept, so people know whether to continue or to send the message again.
                if outcome.error_code != "harness_missing":
                    try:
                        session_store.put(session_id, pack(workdir))
                        _mark("session_saved_after_failure")
                        failure_note = SAVED_AFTER_FAILURE
                    except Exception as error:  # noqa: BLE001 - the turn's own failure is what gets reported
                        code = error.code if isinstance(error, ArchiveError) else type(error).__name__
                        log.error("session state not saved after a failed turn: %s", code)
                        failure_note = TOO_LARGE_AFTER_FAILURE if code == "session_too_large" else NOT_SAVED_AFTER_FAILURE
            elif session_id and session_store is not None:
                # The turn is reported complete only after its state is saved. If the save fails, the turn fails.
                try:
                    session_store.put(session_id, pack(workdir))
                    _mark("session_saved")
                except Exception as error:  # noqa: BLE001 - a turn whose state is not saved must not look complete
                    code = error.code if isinstance(error, ArchiveError) else type(error).__name__
                    log.error("session state not saved: %s", code)
                    sequencer.send(
                        "failed",
                        code="session_too_large" if code == "session_too_large" else "session_state_not_saved",
                        message=(
                            TOO_LARGE_AFTER_REPLY
                            if code == "session_too_large"
                            else "The conversation could not be saved, so this reply is not kept. Send the message again."
                        ),
                    )
                    return 1
            if baseline is not None and summary_dir is not None and outcome.ok and not run_finished.is_set():
                _send_workspace(sequencer, summary_dir, baseline)
        if run_finished.is_set():
            return 0
        api_key = ""  # drop the reference as soon as the harness has finished

        if outcome.ok:
            sequencer.send("progress", text="Writing the reply")
            reply = extract_reply_files(outcome.final_text)
            for name, content in reply.files:
                sequencer.send("file", name=name, content=content)
            if reply.message:
                sequencer.send("message", text=clip(reply.message))
            sequencer.send("completed")
            _mark("completed")
            return 0
        # The hub takes at most FAILURE_MESSAGE_LIMIT characters, so the error's own text is shortened to fit the note.
        room = FAILURE_MESSAGE_LIMIT - (len(failure_note) + 1 if failure_note else 0)
        message = f"{(outcome.error_message or '')[:room]} {failure_note}".strip()
        sequencer.send("failed", code=outcome.error_code or "runtime_failed", message=message)
        return 1
    except HubError as error:
        log.error("hub refused or unreachable while reporting: %s %s", error.status_code, error.code)
        if error.status_code != 409:  # 409 means the run already finished on the hub; there is nothing to report
            try:
                sequencer.send("failed", code="hub_rejected", message=f"The hub refused the run's output (HTTP {error.status_code}).")
            except HubError:
                pass  # the hub is unreachable; its sweeper will fail the run
        return 4


def _enable_push(folder: str, repository: str, ref: str, write_token: Callable[[str], str]) -> bool:
    """Give the clone a push credential for this run. Returns False, and the run goes on without push, if that fails."""
    if ref in PROTECTED_REFS:
        log.error("push not enabled: %s is protected", ref)
        return False
    try:
        configure_push(folder, token=write_token(repository))
    except (PublishError, GitHubError) as error:
        log.error("push not enabled: %s", error.code)
        return False
    return True


def make_write_token(config: Config, read_secret: Callable[[str, str], str], http: httpx.Client) -> Callable[[str], str]:
    """A function that gives a write token for one repository. Called once per write run, before the agent starts."""

    def token(repository: str) -> str:
        if not config.github_app_id or not config.github_installation_id:
            raise GitHubError("github_not_configured")
        try:
            private_key = read_secret(config.project_id, config.github_key_secret_name)
        except Exception as error:
            raise GitHubError("github_key_unavailable", type(error).__name__) from error
        return installation_token(
            http,
            app_id=config.github_app_id,
            installation_id=config.github_installation_id,
            private_key_pem=private_key,
            repo_full_name=repository,
            write=True,
        )

    return token


def make_repo_preparer(
    config: Config, read_secret: Callable[[str, str], str], http: httpx.Client
) -> Callable[[str, str, str], bool]:
    """Build the function that prepares a repository: read the App key, get a token, clone one branch."""

    def prepare(repository: str, ref: str, destination: str) -> bool:
        if not config.github_app_id or not config.github_installation_id:
            raise GitHubError("github_not_configured")
        try:
            private_key = read_secret(config.project_id, config.github_key_secret_name)
        except Exception as error:
            raise GitHubError("github_key_unavailable", type(error).__name__) from error
        token = installation_token(
            http,
            app_id=config.github_app_id,
            installation_id=config.github_installation_id,
            private_key_pem=private_key,
            repo_full_name=repository,
        )
        private_key = ""
        return clone_repository(repo_full_name=repository, ref=ref, token=token, destination=destination)

    return prepare
