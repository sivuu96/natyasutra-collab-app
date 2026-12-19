# Runtime

The runtime is the service that performs agent runs. It runs as a Cloud Run service with one warm instance. The hub sends it one invocation at a time; the runtime does the work, reports to the hub, and returns. It holds no credentials of its own: it gets a one-use lease from the hub with each request, reads its secrets from Google Secret Manager, keeps each session's saved state in Cloud Storage, and sends everything it does back to the hub as events.

Source: `runtime/`. Image: `runtime/Dockerfile`. Python package: `runtime/collab_runtime/`. Tests: `runtime/tests/`.

For the whole flow in pictures, including what the agent sees, see [Architecture](../architecture.md#7-the-runtime-service-step-by-step).

## What is in the image

| Part | Detail |
|---|---|
| Base | `node:22-bookworm-slim` |
| Agent | Claude Code CLI, pinned by `ARG CLAUDE_CODE_VERSION` (currently `2.1.322`). Upgrade on purpose, after reading the release notes. |
| PDF rendering | `poppler-utils`. The CLI's read tool uses its `pdftoppm` program to read PDF pages. |
| Tools | Python 3 in a virtual environment (`httpx`, `pyjwt`, `cryptography`, `google-cloud-secret-manager`, `google-cloud-storage`), `git`, `ca-certificates` |
| User | `runner` (uid 10001), no login shell. The image holds no secrets. |
| Entry point | `python3 -m collab_runtime`, which starts the HTTP service on `$PORT` |

Build from the repository root, so the image contains `runtime/`:

```
docker build -f runtime/Dockerfile -t <region>-docker.pkg.dev/<project>/agent-runtime/collab-agent-runtime:<tag> .
```

## The HTTP service

| Endpoint | Purpose |
|---|---|
| `POST /runs` | Run one invocation. The body is `{"execution_name": "...", "lease": "..."}`. The request stays open until the run ends, then the response is `200 {"exit_code": n}`. |
| `GET /healthz` | Returns `200 {"status": "ok"}`. |

- Cloud Run allows only the hub's dispatcher account to call it (`run.invoker`). The service does not check tokens itself.
- The service runs at concurrency 1, so one request is one run. A second request for an execution that is already running here gets `409 already_running`.
- A request that is missing either field, or is not JSON, gets `400`. Request bodies are never logged, because they contain the lease.

## Configuration

The service gets these from its environment. The hub sends the per-run values in the request; the rest are set on the service.

| Variable | Set by | Purpose |
|---|---|---|
| `HUB_BASE_URL` | service | Where to exchange the lease and send events. Required. |
| `PORT` | Cloud Run | The port to listen on. Default `8080`. |
| `GCP_PROJECT_ID` | service | Project for Secret Manager. Default `natyasutra-agents`. |
| `ANTHROPIC_SECRET_NAME` | service | The secret holding the credential. Default `anthropic-api-key`. It may hold an API key or a subscription OAuth token (see below). |
| `GITHUB_KEY_SECRET_NAME` | service | Default `github-app-key`. |
| `GITHUB_APP_ID`, `GITHUB_INSTALLATION_ID` | service | Identify the GitHub App and its installation. |
| `SESSION_BUCKET` | service | The Cloud Storage bucket that keeps each session's saved state, `natyasutra-agent-sessions`. Unset means sessions keep only the transcript, as before saved state existed. |
| `CLAUDE_MODEL` | service | The model used when a turn names none. Default `claude-haiku-5-5`. A session turn names its own model (see below). |
| `CLAUDE_BINARY` | image | Default `claude`. |
| `AUTO_COMPACT_WINDOW` | service | The context size, in tokens, that the agent's CLI compacts against. It is passed to the CLI as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`. Default `200000`. `auto` leaves it to the CLI, which for some models (Opus) allows a far larger context, and every call then re-reads more and uses more of the plan's limits. A value that is not a whole number of tokens is ignored. Change it with `gcloud run services update ... --update-env-vars AUTO_COMPACT_WINDOW=<n>`, with no rebuild. |
| `RUN_TIMEOUT_SECONDS` | service | Default `1500` (25 minutes). |
| `HEARTBEAT_SECONDS` | service | Default `30`. |

## A run, step by step

1. **Receive the request** and claim the execution name. A second request for the same name is refused with `409`.
2. **Exchange the lease** with `POST /api/v1/internal/executions/exchange`, giving the execution name. The hub returns the prompt, the agent's handle, the repository and branch, the session ID if the run belongs to a session, the bare message, whether the agent may write and whether the message asks for a push, and a runtime token. The exact fields are in [Architecture section 16](../architecture.md#163-exchange-runtime-to-hub). If the hub refuses, the run stops with exit code 3 (see [Execution](execution.md#one-use-run-leases)). A transient failure is retried for about 90 seconds, well inside the lease's 10 minutes: a connection error, a `5xx`, `408` or `429`, or a `403` that isn't the hub's own JSON answer (an edge or proxy answering while the hub redeploys). A refusal from the hub itself is not retried. If the hub used the lease but its answer was lost, the retry is refused with `lease_used`.
3. **Report `started`.** If the harness is not supported, report `failed` and stop.
4. **Read the Anthropic key** from Secret Manager. If that fails, report `failed` (`secret_unavailable`). The run never continues without its key.
5. **Restore the session's saved state** (session runs only, when `SESSION_BUCKET` is set). The runtime downloads the session's archive. If there is one, it unpacks it into the session's working folder and the run continues from it (see [Saved session state](#saved-session-state)). If there is none, this is the first turn of the session, and the run starts from the transcript in the prompt.
6. **Get the repository.** With a restored state, the saved repository is used as it is. Otherwise the runtime signs a 10-minute JWT with the GitHub App key, asks GitHub for an installation token limited to the one repository (read-only, or write for a run of a flagged agent that asks for a push), and shallow-clones the branch (`--depth 50 --single-branch`). It passes the token with an extra header, not in the clone URL, and clears the credential helper. A run that asks for a push also gets the push credential written into the clone (see [Write runs](#write-runs)).
7. **Record the folder.** The runtime lists the repository's files and their hashes, so it can tell what this turn changes (see [Working folder summary](#working-folder-summary)).
8. **Start the model proxy.** A local proxy starts on 127.0.0.1 on a random port, holding the Anthropic key. The Claude Code process is given only the proxy's address and a placeholder. See [Architecture](../architecture.md#8-the-model-proxy).
9. **Run Claude Code** in the working folder. The command and its arguments are in [What the Claude Code process sees](../architecture.md#9-what-the-claude-code-process-sees).
10. **Report progress** while it works: `Preparing the repository…`, `Running the agent`, and `Writing the reply`.
11. **Take files out of the reply.** The agent returns a file as a block in its reply, `<file name="plan.md">…</file>`. The runtime sends each good file as a `file` event and removes the block from the reply. At most five files per reply, each at most 100 KB, with names of letters, digits, dots, dashes and underscores. Refused files are noted in the reply text.
12. **Save the session's state** (session runs only). After a successful turn, the runtime packs the folder and the CLI's session files and uploads them. The turn is not reported complete until the upload succeeds. If the upload fails, the turn fails. A turn that failed, timed out or was cancelled is saved too, so the next message continues from what the agent had done.
13. **Send the working folder summary** (session runs only). A `workspace` event carries the file list, this turn's changes and the diff. It is for display only: if it cannot be built or stored, the turn still completes.
14. **Report the reply and finish**: `message`, then `completed`. On error, `failed` with a code and a short message.
15. **Stop the proxy and clean up.** Claude Code runs in its own process group, and when it ends the whole group is stopped, so a program the agent left running, such as a dev server, does not outlive the run and hold memory or ports on an instance the next run may reuse. A program that moves itself into a new session (`setsid`) escapes this. The proxy forgets the key. A session's working folder is deleted; the saved copy is what the next turn uses. Other runs use a temporary folder, which is also deleted.

The runtime sends a heartbeat every 30 seconds while the agent runs. A run that exceeds `RUN_TIMEOUT_SECONDS` is stopped. If the hub cancels the run, the runtime stops Claude Code at its next heartbeat.

Each run logs `timing stage=<name> ms=<n>` lines, measured from the start of the run: `start`, `exchanged`, `secret_read`, `session_restored` (session runs with saved state), `repo_ready`, `agent_started`, `first_output`, `agent_finished`, `session_saved` (or `session_saved_after_failure`), and `completed`. They are in the service's Cloud Logging entries.

### Working folder

- **A session's folder** is `natyasutra-sessions/<session id>` in the system temporary folder. It holds `repo/` (the clone) and `home/` (the CLI's own files). The name is the same for every turn, so the CLI keeps one project folder per session.
- **Before a run** the folder is cleared, so a leftover from an earlier run on the same instance cannot leak in. **After a run** it is removed. The saved copy is the only copy that persists.
- **Other runs** (channel mentions) use a fresh temporary folder that is deleted when the run ends.

### Prompt the agent receives

The prompt is built in this order:

1. The file instructions: the agent returns files as `<file name="…">` blocks, must read PDFs longer than 20 pages in ranges of at most 20 pages, and must treat earlier conversation as history.
2. For a run of an agent that may write: the write instructions (see [Write runs](#write-runs)).
3. If the repository is empty: a note that there are no commits and no files, and not to invent code.
4. The message. For a session's first turn, the message is preceded by the session's earlier turns from the transcript. For a later turn, only the new message is sent, because the saved conversation already holds the history.

The full layout is in [Architecture](../architecture.md#9-what-the-claude-code-process-sees).

### Response codes

The response is `200` once the run has ended, whatever its outcome. The `exit_code` says how it ended:

| Code | Meaning |
|---|---|
| 0 | The run finished and the hub has the result. |
| 1 | The run failed. A `failed` event was sent. |
| 3 | The hub refused the exchange (for example, the lease was used or expired), or could not be reached for 90 seconds. Nothing was reported, because there is no token to report with. The hub's sweeper will fail the run. |
| 4 | The hub could not be reached while reporting. |

The hub does not read `exit_code`. It is for the logs.

## Saved session state

Each session's state is one archive in the bucket `natyasutra-agent-sessions`, named `sessions/<session id>.tar.gz`. It holds two things:

- **The repository folder** as the agent left it, including uncommitted changes and the `.git` history. Folders that are rebuilt from source (`node_modules`, virtual environments, caches, `__pycache__`, `.next`), folders of throwaway test output (`.out`, `test-results`, `playwright-report`, `coverage`) and links are left out. Files git tracks in those folders are kept.
- **The CLI's session files**: the conversation file for the session (every prompt, reply and tool result), and the CLI's small configuration file.

Rules:

- **Save** happens after each successful turn, before the turn is reported complete. A turn that failed (including hitting a usage limit), timed out or was cancelled is also saved, with the conversation and files as far as the agent got, so "continue" picks up from there. The failed turn's own error is what is reported, with a note saying whether its work was kept: "The work so far is saved…" or, when the save failed, that the next message starts from the previous reply (and, for `session_too_large`, to ask the agent to delete large files). The whole message stays within the hub's 500-character limit. Only a turn whose CLI never started saves nothing.
- **Restore** happens before the agent starts. Restoring is strict: an archive may hold only the repository, the CLI's session files and its configuration file. Any link, or any other path, is refused before anything is written, and the turn fails with `session_state_invalid`.
- **Resume** uses the CLI's `--resume <session id>`. The first turn of a session uses `--session-id`, so the CLI creates the conversation under the session's ID.
- **Size.** An archive above 300 MB is refused, and the turn fails with `session_too_large` rather than keeping a partial copy. The previous save is kept. On 19 Dec 2026 a session reached this limit with 270 MB of parity screenshots in `e2e/.out`, which is why test output is now left out.
- **Retention.** The bucket's lifecycle rule deletes an archive 60 days after its last save. The bucket keeps deleted and overwritten objects for 7 days (soft delete).
- **Access.** Only the runtime's service account can read or write the bucket.

## Working folder summary

After each successful session turn, the runtime sends a `workspace` event describing the folder:

- **The file list:** every file the folder holds, with its size, up to 2,000 files. Files git ignores (such as local `.env` files) are left out, so the list matches the diff. Outside a git repository, the plain folder contents are used.
- **The changes in this turn:** files added, changed or removed since the start of the turn. Changes are found by comparing content hashes, so a file rewritten with the same content is not a change. Up to 500 changes.
- **The diff:** all uncommitted changes against the branch, including new files, up to 100,000 characters. A longer diff is cut and marked as truncated.

The summary is for display only. If it cannot be built or the hub refuses it, the turn still completes and a warning is logged.

## Events

Each event goes to `POST /api/v1/internal/executions/events` with the runtime token as a bearer credential. The body is:

```json
{ "sequence": 3, "type": "output", "text": "..." }
```

| Type | Fields | Effect in the hub |
|---|---|---|
| `started` | | Marks the run started. |
| `progress` | `text` | Shows a stage line above the message box. Not stored. |
| `heartbeat` | | Keeps the run alive for the sweeper. |
| `output` | `text` | Streams text to the viewers. Not stored. Long text is sent in pieces of at most 20,000 characters. |
| `file` | `name`, `content` | Keeps a text file the agent returned, up to five per run. Sent before the reply. Not shown as a message. |
| `workspace` | `file_count`, `total_bytes`, `files`, `changes`, `diff`, `diff_truncated` | Stores the working folder summary for a session turn. Not shown as a message. Ignored for channel runs. |
| `model` | `text` | The model the CLI started with, read from its first output line. The hub stores it with the run, so the reply's label shows what ran. A failure to send it never fails the turn. |
| `message` | `text` | Saves the reply: a channel message, or a session transcript entry. A reply longer than 20,000 characters is shortened, with a note. |
| `completed` | | Marks the run completed. |
| `failed` | `code`, `message` | Marks the run failed, with the code and message shown to the user. |

Rules:

- `sequence` starts at 0 and counts up by one. The hub stores each sequence number once, so a retried event is recognised and answered with `{"duplicate": true}`.
- A run that is already finished refuses further events, so a late event cannot change its result.
- Failure messages are limited to 500 characters, and a file's content to 100,000 characters.
- The runtime removes the Anthropic key from memory once the harness has finished, and it redacts the key and `sk-ant-…` patterns from anything it sends.

## Security

- The Anthropic key never enters the Claude Code process. The proxy holds it and adds it to each request. The CLI sees only the proxy's address and a placeholder. The proxy forwards only `/v1/` paths and stops when the run ends.
- **The agent has a shell.** Every run has `Bash`, which the folder rules do not limit. The read and search tools are limited to the run's folder by permission rules, and those rules were tested on Linux with the pinned CLI. A run for a flagged agent also has `Edit` and `Write` in its folder, with `.git` denied to those two tools.
- **Accepted exposure.** The shell can reach the runtime's process memory and the Google metadata server. From there, the model key and the GitHub App key can be reached, and the shell can send anything it can read to any host. This was accepted deliberately. See [Security](../security.md#7-agent-safety-rules).
- The runtime trusts nothing it receives except the hub's answer to its lease. Its token expires after 45 minutes and works only for its own invocation.
- The GitHub token covers one repository. A read token is used for clones; a write token is requested only for a run that asks for a push.
- The App's private key is in Secret Manager, never in the image or the environment.
- The service's account (`agent-runtime`) can read the two secrets, write the session bucket and write logs, and nothing else. See [deployment](../deployment.md#34-service-accounts-and-roles).
- stderr from Claude Code is written to a temporary file, and only its last 300 characters are reported, after redaction.

## Write runs

A run gets write access only when the agent is flagged for writing (`agents.can_write`) and the repository is set. Such a run has `Edit` and `Write` in its folder, and Bash, so it can change files there.

Pushing needs the trigger `#commit-push` in the message that started the run. The hub decides this from the current message only; earlier turns of a session are not checked. Only then:

1. The runtime refuses the push if the agent's branch is `main` or `master`.
2. Otherwise it requests a write token for the repository, and writes it into the clone's git config as an `Authorization` header for `https://github.com/`. It also sets the commit author `NatyaSutra agent`, and `core.hooksPath` to `/dev/null`. If this fails, the run continues without push, and the agent is told so.
3. The agent commits and pushes itself, with `git push origin HEAD:refs/heads/<branch>`.

Without the trigger, no write token is requested, the agent may still change files in its folder, and those changes are kept in the saved state but not pushed.

The agent can read the write token from the clone's config. The token covers one repository and expires within an hour. The runtime does not check the agent's commits (protected names, symbolic links) or its push targets, because the agent's git runs them itself. Branch protection on GitHub is the control that stops a push to `main`; see [Security](../security.md).

## Limits

- One request is one run. A session's working folder is removed at the end of each turn; its saved state is what persists.
- A run is cut off if Cloud Run stops its instance in the middle of it. The runtime does not handle that signal. The hub's sweeper fails the run after about 5 minutes without a heartbeat. A session's last saved state is still the state for its next turn.
- The CLI's own memory is the saved conversation. Before a session's first saved turn, the transcript's history (up to 40 turns and 20,000 characters) is the only memory.
- A failed, timed-out or cancelled turn is in the saved conversation up to where it stopped. The reply it was writing when it stopped is not. A turn cut off because Cloud Run stopped the instance is not saved. See [Architecture](../architecture.md#6-a-session-turn).
- A restored repository is not refreshed from GitHub. Changes pushed to the branch by someone else after the last turn are not in it.
- The agent cannot open pull requests. Through its shell it can reach any network host. A flagged agent is told to push only to its own branch and never to main or master, and branch protection on GitHub is what enforces that.
- Scanned PDFs have no text layer, and poppler does not run OCR. Whether the agent can read such pages is not verified.
- Only `claude_code` is supported. Any other harness reports `unsupported_harness`.

## Tests

```
cd runtime
python -m pytest -q
```

The tests use a fake hub and a fake Claude Code binary, and a stand-in upstream for the proxy. They cover the exchange, event ordering and the duplicate answer, redaction, cancellation, timeouts, missing secrets, the command line and tool rules passed to Claude Code, the proxy (key added, placeholder dropped, `/v1/` only, no key in replies), the reply files and their limits, the saved state (round trip, refused paths and links, rebuildable folders left out), the working folder summary (file list, changes, diff and its limit, git-ignored files), the write token's scope, and the HTTP service's requests. The saved state was also checked end to end with the real CLI and a stub model, across separate containers, and against the real bucket.

## Choosing the model and the credential

**Model.** Each session turn carries the model chosen in the session screen. The hub checks it against its list
(`backend/app/services/model_choice.py`: Haiku 5.5, Sonnet 5.5, Opus 5.5, Fable 5.2) and returns it in the lease exchange. The runtime
passes it to the CLI as `--model`. A turn that names none, or an unusual value, uses `CLAUDE_MODEL`. A resumed session may change model on any
turn. The model that wrote a reply is stored with the run and shown on the reply.

**Credential.** The secret named by `ANTHROPIC_SECRET_NAME` holds either an API key or an OAuth token from `claude setup-token`.
The runtime decides by the value's prefix (`sk-ant-oat` is an OAuth token). The credential stays in the runtime process either way:

| Credential | The CLI's environment | What the proxy sends upstream |
|---|---|---|
| API key | `ANTHROPIC_API_KEY=held-by-runtime` | `x-api-key: <key>` |
| OAuth token | `CLAUDE_CODE_OAUTH_TOKEN=held-by-runtime` | `authorization: Bearer <token>`, and `oauth-2025-04-20` added to `anthropic-beta` if missing |

Only one placeholder is set, because the CLI prefers an API key when both exist. Anthropic's terms limit subscription OAuth to ordinary
individual use of the account holder; see the note in [security.md](../security.md).

## Usage logging

The proxy measures every model call (`POST /v1/messages`) and logs it under `collab.usage`:

- `model_call n=… model=… status=… ms=… context=… input=… cache_write=… cache_read=… output=… limits={…}`: one per call.
  `context` is the whole prompt the call carried (input + cache write + cache read). `limits` holds every
  `anthropic-ratelimit-*` header and `retry-after` from the reply; on a subscription token these show the 5-hour and weekly
  window state. A refused call is logged as a warning with the first 400 characters of the API's error text.
- `run_usage calls=… refused=… input=… cache_write=… cache_read=… output=… largest_context=… models={…} last_limits={…}`:
  one per run, when the proxy stops.

The lines never contain the credential: only the request's model name, the reply's usage numbers, its rate-limit headers and
its error text are read. To see them: Cloud Run → `collab-agent-runtime-service` → Logs, filter `model_call` or `run_usage`.
