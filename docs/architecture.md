# Architecture

This page explains how the whole system works: what runs where, how a message becomes an agent reply, and exactly what the agent's Claude Code process sees. Diagrams are Mermaid, which GitHub and most Markdown viewers render; the text under each diagram says the same thing.

Each component also has its own page:

- [Backend](components/backend.md): API routes, models, configuration and services
- [Frontend](components/frontend.md): pages, routes and live updates
- [Execution](components/execution.md): the run queue, leases, dispatch and the sweeper
- [Runtime](components/runtime.md): the service that runs an agent, step by step
- [Deployment](deployment.md) and [Security](security.md)

## 1. The pieces

| Piece | Where it runs | What it does |
|---|---|---|
| Browser app | The user's browser, served by the hub | Shows projects, channels, tasks, decisions, agents, sessions, people and activity. |
| Hub | Render web service, one instance | Serves the API, the WebSocket, the web app, the outbox worker and the sweeper. The only part that writes to the database. |
| Database | Supabase PostgreSQL | All state: users, projects, messages, runs, sessions, audit. |
| Runtime service | Google Cloud Run, `collab-agent-runtime-service`, one warm instance | Runs one agent invocation at a time: reads the repository, runs Claude Code, reports back. |
| Model proxy | Inside the runtime process | Holds the Anthropic key and forwards the CLI's API calls. |
| Claude Code CLI | A child process of the runtime, one per run | The agent itself. It reads the repository and writes the reply. |
| Secret Manager | Google Cloud | Holds the Anthropic key and the GitHub App key. |
| Session bucket | Google Cloud Storage, `natyasutra-agent-sessions` | Holds each session's saved state: its repository folder and Claude Code's conversation files. Read and written only by the runtime. |
| GitHub | github.com | The repositories. The runtime reads them through a GitHub App. Read-only by default; an agent the operator flags for writing can also push to its own branch. |
| Anthropic API | api.anthropic.com | The model. Reached only through the proxy. |
| Brevo | brevo.com | Sends password reset emails. |

Nothing runs on a team member's machine.

## 2. Deployment map

```mermaid
flowchart LR
    subgraph Browser
        UI[Web app]
    end
    subgraph Render
        HUB[Hub: API, WebSocket, outbox worker, sweeper]
    end
    subgraph Supabase
        DB[(PostgreSQL)]
    end
    subgraph GoogleCloud[Google Cloud]
        SVC[Runtime service<br/>one warm instance]
        SM[(Secret Manager)]
        GCS[(Session bucket)]
        IAM[Cloud Run IAM]
    end
    GH[(GitHub repositories)]
    API[Anthropic API]
    MAIL[Brevo]

    UI -- HTTPS and WebSocket --> HUB
    HUB -- SQL --> DB
    HUB -- identity token, POST /runs --> IAM --> SVC
    SVC -- lease exchange and events, runtime token --> HUB
    SVC -- read secrets --> SM
    SVC -- session state, after each turn and at restore --> GCS
    SVC -- clone (read), push for flagged agents (write) --> GH
    SVC -- model calls through the proxy --> API
    HUB -- reset emails --> MAIL
```

- The hub is one instance. It runs the API, the realtime WebSocket, the outbox worker and the sweeper in one process.
- The runtime service is private. Cloud Run accepts requests only from the hub's dispatcher account.
- Secrets are read by the runtime at run time, with the service's own account. The hub never holds the Anthropic or GitHub key.

## 3. Inside the hub

```mermaid
flowchart TB
    subgraph API[Routers: app/api]
        R1[auth, workspace, work]
        R2[discussions and channels]
        R3[agents and invocations]
        R4[sessions]
        R5[runtime endpoints<br/>exchange and events]
        R6[realtime WebSocket]
    end
    subgraph SVC[Services: app/services]
        S1[authz: who may see what]
        S2[agents: mentions, turns, cancel]
        S3[execution: outbox, leases]
        S4[leases: exchange checks, runtime tokens]
        S5[runtime_events: apply events]
        S6[transcript: session prompt]
        S7[files, email, password_reset]
        S8[sweeper: stuck runs]
        S9[providers: Cloud Run service]
    end
    subgraph Core[Shared]
        DB[(PostgreSQL via SQLAlchemy)]
        HUBRT[Realtime hub: fan-out to sockets]
        AUDIT[audit log]
    end
    R1 --> S1
    R2 --> S2
    R3 --> S2
    R4 --> S2
    R4 --> S6
    R5 --> S4
    R5 --> S5
    R6 --> HUBRT
    S2 --> S3
    S3 --> S9
    S5 --> S6
    S8 --> S3
    S1 --> DB
    S2 --> DB
    S3 --> DB
    S5 --> DB
    S5 --> HUBRT
    R1 --> AUDIT
    S2 --> AUDIT
```

- **Routers** only parse requests, check the login and call services.
- **authz** is the single place that decides whether a person may see a project, and at what role.
- **agents** creates invocations and session turns. It runs inside the same transaction as the message that caused it.
- **execution** (the outbox) records dispatch work, hands it to the provider, and mints the run's lease.
- **leases** checks a lease when the runtime exchanges it, and issues the runtime token.
- **runtime_events** applies every event a run sends, and publishes the matching live update.
- **transcript** builds the prompt for a session turn from its earlier turns.
- **sweeper** fails runs that stop responding.

## 4. Data model

| Table | What it holds |
|---|---|
| `users`, `auth_sessions`, `password_resets` | Accounts, sign-in sessions (only a hash of each token), and reset links (only a hash, one use). |
| `teams`, `team_memberships` | Teams, and who belongs to them. |
| `projects`, `project_memberships`, `channels` | Projects, roles (owner, admin, member, viewer), and channels. |
| `messages` | Channel messages, from people and from agents. |
| `tasks`, `decisions`, `decision_revisions` | Work items and decisions, with their history. |
| `project_events` | Every change, with a per-project sequence number. Replayed to reconnecting browsers. |
| `audit_events` | Who did what, with no message bodies or credentials. |
| `agents`, `project_agents` | Agents: owner, handle, repository, branch. Which projects each is attached to. |
| `agent_invocations` | One row per run: channel or session, status, prompt, error. |
| `invocation_files` | Up to five text files a run returned, with their content. |
| `agent_sessions`, `agent_session_messages` | Sessions with an agent, their visibility and status, and their transcripts. |
| `session_workspace_turns` | One row per saved session turn: the working folder's file list, the changes in that turn, and the diff. Not the files themselves. |
| `execution_outbox` | Work waiting to be dispatched: attempts, retry time, claim lease. |
| `invocation_leases` | One-use run credentials, stored as hashes, bound to the execution. |
| `run_events` | Every event a run sent, by sequence number, to drop duplicates. |

Soft deletion: a session that is deleted keeps its rows, with `deleted_at` set. Every list, page and download hides it.

The session's saved state (the repository folder and the Claude Code conversation) is not in the database. It is one archive per session in the session bucket, described in [section 7](#7-the-runtime-service-step-by-step) and [Runtime](components/runtime.md#saved-session-state).

## 5. A channel mention, end to end

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant H as Hub
    participant DB as Database
    participant W as Outbox worker
    participant S as Runtime service
    participant A as Anthropic (via proxy)

    B->>H: POST message "@claude check the plan"
    H->>DB: save message, invocation (queued), outbox row (one transaction)
    H-->>B: 201 Created
    H-->>B: live: message.created, agent.invocation.created (WebSocket)
    W->>DB: claim the outbox row
    W->>DB: mint a one-use lease (hash stored)
    W->>S: POST /runs {execution_name, lease}, identity token (background thread)
    W->>DB: bind lease to execution, outbox row done
    S->>H: POST /internal/executions/exchange (lease)
    H->>DB: check lease, mark used, invocation accepted
    H-->>S: prompt, repository, runtime token (45 min)
    S->>H: events: started, progress, heartbeat (runtime token)
    H->>DB: store event sequence, invocation running
    S->>A: Claude Code calls the model through the proxy
    S->>H: output (streamed text, live only)
    S->>H: file (0 to 5), then message (the reply), then completed
    H->>DB: save file rows, channel message, status completed
    H-->>B: live: message.created (the reply), agent.invocation.completed
```

In words:
1. The browser sends the message to the hub. The hub saves the message, an invocation marked `queued` and an outbox row in one transaction, then answers `201`. Nothing has started yet.
2. The worker (inside the hub, every few seconds) picks up the outbox row. It creates a one-use lease for this run and stores only its hash.
3. The worker sends the run to the runtime service, in a background thread so it doesn't wait. The request carries the execution name and the lease, signed with the hub's dispatcher identity.
4. The runtime exchanges the lease for the run's context: the prompt, the repository and a runtime token valid for 45 minutes. The hub marks the lease used and the invocation `accepted`.
5. The runtime reports progress and heartbeats, then runs Claude Code (section 7). Its output arrives as events.
6. The hub stores files and the reply, and pushes each change to open browsers. The reply appears in the channel with no page reload.

## 6. A session turn

A session turn follows the same path, with three differences:

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant H as Hub
    participant DB as Database
    participant S as Runtime service

    B->>H: POST turn "Now add a risks section"
    H->>H: check: sender is the session owner, or a project owner for a shared session
    H->>H: refuse if the session is closed, deleted, or a turn is running
    H->>DB: save the user's message and the invocation (one transaction)
    S->>H: exchange lease
    H-->>S: prompt and message; the prompt has the earlier turns only on a session's first turn
    S->>S: restore the session's saved state (a later turn), or start a new one (the first turn)
    S->>H: events ... workspace summary, message (saved as a session message)
    S->>S: save the session's state before completed
```

- **Who may send.** The session's owner, and for a shared session also any project owner. Admins and other members can read a shared session but not send to it.
- **The prompt.** The hub sends the runtime the new message, and the prompt. On a session's first turn, the prompt also holds the earlier turns from the transcript, marked as history, not instructions (up to 40 turns and 20,000 characters). On later turns the prompt is the new message alone.
- **One turn at a time.** A second turn is refused until the first finishes.

The conversation carries over through the session's saved state, not through the prompt. After each successful turn, the runtime saves the session's repository folder and Claude Code's own conversation files to the session bucket. The next turn, on whichever instance it lands, restores them and resumes the conversation, the same way Claude Code resumes a conversation on a desktop. The transcript remains the record people read in the app; the saved state is what the agent remembers. See [Runtime](components/runtime.md#saved-session-state).

## 7. The runtime service, step by step

The service is `python -m collab_runtime serve`. Cloud Run keeps one instance running. The instance handles one request at a time, and each request is one agent run. The exact requests, responses and credentials for each step are in [section 16](#16-the-run-protocol-in-detail).

```mermaid
flowchart TD
    A[POST /runs arrives<br/>identity token already checked by Cloud Run] --> B{execution already running here?}
    B -- yes --> C[409 already_running]
    B -- no --> D[exchange the lease with the hub]
    D -- refused --> E[stop, exit code 3]
    D -- accepted --> F[report started]
    F --> G[read the Anthropic key from Secret Manager]
    G --> R{saved state for this session?}
    R -- yes --> S[restore the session folder and conversation files]
    R -- no --> H[make a repository token and clone the branch into the folder]
    S --> K[start the model proxy on 127.0.0.1, holding the key]
    H --> K
    K --> L[start Claude Code in the folder, pointed at the proxy]
    L --> M[stream its output as events, heartbeat every 30 s]
    M --> N[take file blocks out of the reply, send file events]
    N --> T{session turn that succeeded?}
    T -- yes --> U[save the folder and conversation files to the bucket]
    U --> V[send the working folder summary]
    V --> O[send the reply as a message event, then completed]
    T -- no --> O
    O --> P[stop the proxy, delete the folder]
    P --> Q[200 with exit code]
```

Step by step:

1. **Receive.** The request must carry an execution name and a lease. If the same execution is already running on this instance, it is refused.
2. **Exchange.** The runtime calls the hub's exchange endpoint with the lease. The hub's checks are in [Execution](components/execution.md#one-use-run-leases). The reply holds the prompt, the repository, the branch and the runtime token.
3. **Start.** The runtime reports `started`. If the agent type is unknown, it reports a failure and stops.
4. **Read the key.** The Anthropic key is read from Secret Manager with the service's own account. It stays in memory.
5. **Restore or clone.** For a session with a saved state, the runtime downloads it from the session bucket and unpacks the repository and the conversation files into the session's folder, which is cleared first. The agent resumes the conversation from there. Otherwise the GitHub App key is read, a token is made that can read one repository, and the runtime clones the branch (depth 50, one branch). An empty repository is not an error: the agent is told it has no files.
6. **Start the proxy.** A local proxy starts on a random port on 127.0.0.1, with the key. Section 8 explains it.
7. **Start Claude Code.** The CLI starts in the folder, with the arguments and environment in section 9. A session's first turn starts a new conversation under the session's ID; later turns resume it.
8. **Stream.** Each complete piece of text the agent writes becomes an `output` event. A heartbeat is sent every 30 seconds, so the hub knows the run is alive.
9. **Files.** The runtime takes `<file name="...">` blocks out of the final reply and checks them. Up to five files, at most 100 KB each, with safe names. Each good file is sent as a `file` event.
10. **Save.** After a successful session turn, the folder and the conversation files are packed and uploaded to the session bucket. The turn is not reported complete until the upload succeeds. A failed, timed-out or cancelled turn is saved as far as it got, so the next message can continue it.
11. **Summary.** After a session turn, a `workspace` event carries the folder's file list, this turn's changes and the diff. It is for display; if it fails, the turn still completes.
12. **Reply.** The remaining text is sent as a `message` event, then `completed`. If the agent failed, a `failed` event carries a short code and message.
13. **Clean up.** The proxy stops and forgets the key. A session's folder is deleted; its saved copy stays in the bucket. Other runs' temporary folders are deleted too.
14. **Answer.** The HTTP response carries the exit code. The hub's dispatch thread only logs it. The result itself reached the hub as events.

Limits: a run may take 25 minutes (`RUN_TIMEOUT_SECONDS`). The Cloud Run request may last 30 minutes. The runtime writes a timing line for each stage, so you can see where a run's time went.

## 8. The model proxy

The Claude Code process must call the Anthropic API, which needs the key. The key is not given to that process. The runtime runs a small proxy in the same process as the service:

```mermaid
sequenceDiagram
    autonumber
    participant CLI as Claude Code (child process)
    participant P as Model proxy (runtime, 127.0.0.1)
    participant API as api.anthropic.com

    Note over CLI: environment: ANTHROPIC_BASE_URL = the proxy's address<br/>ANTHROPIC_API_KEY = a placeholder
    CLI->>P: POST /v1/messages (placeholder key, its own headers)
    P->>P: drop the placeholder and any other credential header
    P->>API: POST /v1/messages with the real key added
    API-->>P: streamed reply
    P-->>CLI: same stream, passed through as it arrives
```

- The proxy forwards only paths that start with `/v1/`. Anything else gets a `404`.
- It never sends the key back to the CLI. Its error replies say only that the model service is unavailable.
- It listens on 127.0.0.1 on a random port. It stops, and forgets the key, when the run ends.
- Only the runtime process holds the key. The CLI's environment contains the proxy's address and the placeholder.

Tested in the Linux runtime image with the real CLI (2.1.322): the proxy added the key to requests, and the CLI itself never had it. The API side was a stand-in during testing, so the real API is confirmed only by production use.

## 9. What the Claude Code process sees

This is the complete picture of what the agent gets in one run.

**Command line** (built in `harness.py`):

```
claude
  --allowedTools Read(//<folder>/**) Glob(//<folder>/**) Grep(//<folder>/**) Bash
  [--disallowedTools Edit(//<folder>/.git/**) Write(//<folder>/.git/**)]   (flagged agents only)
  [--allowedTools ... Edit(//<folder>/**) Write(//<folder>/**)]            (flagged agents only)
  --session-id <session id>   (a session's first turn)  or  --resume <session id>  (later turns)
  --model claude-haiku-5-5
  -p "<prompt>"
  --output-format stream-json --verbose
```

- `--allowedTools` lists the tools that run without asking. Read, Glob and Grep are limited to the run's folder by a rule. The `//` marks an absolute path.
- **Bash** is allowed for every run, and the folder rules do not limit it. The shell can reach the runtime's process memory and the metadata server, and any file the runtime can read. See [Security](security.md).
- Read-only agents have no `Edit` or `Write`. A flagged agent gets `Edit` and `Write`, limited to the same folder, with `.git/**` denied to both.
- `--session-id` and `--resume` link the run to the session's conversation. A run without a session has neither.
- `-p` runs once, in print mode: it answers the prompt and exits.

**Environment** (the whole environment; nothing is inherited):

| Variable | Value | Meaning |
|---|---|---|
| `PATH` | The runtime's `PATH` | Finds `git` and the CLI. |
| `HOME` | The run's `home/` folder, inside its working folder | Claude Code keeps its settings and conversation files here. For a session, these are the files saved and restored between turns. |
| `LANG` | `C.UTF-8` | Text encoding. |
| `ANTHROPIC_BASE_URL` | The proxy's address | Where API calls go. |
| `ANTHROPIC_API_KEY` | `held-by-runtime` | A placeholder. The proxy adds the real key. |

**Working folder.** For a session, a fixed folder named by the session ID, holding the clone (`repo/`) and the CLI's files (`home/`). It is restored from the session's saved state before the run and removed after it. For a channel mention, a fresh temporary folder.

**Prompt.** The `-p` text is built in this order:
1. The file instructions: the agent returns files as `<file name="…">` blocks, may read PDFs in ranges of 20 pages, and must treat history as history.
2. For a run of an agent that may write: the write instructions. They say whether the run may push, and only with `#commit-push` in the message.
3. If the repository is empty: a note that there are no commits and no files, and not to invent code.
4. The message. On a session's first turn, the message follows the earlier turns from the transcript, in `<earlier_turns>`, with `New message:` before it. On later turns, the message alone: the conversation itself is restored with the session.

**Built into Claude Code.** The CLI adds its own system instructions and describes its tools to the model. It may also read project memory and settings files in the working folder, such as a `CLAUDE.md` in the repository, and it reads its own settings and conversation files from `HOME`.

**What it can read.** Through Read, Glob and Grep: files under the run's folder. Through Bash: anything the runtime's user can read, including files outside the folder, the process's memory and the metadata server. See [Security](security.md).

**What it can write.** Through Bash, anything the runtime's user can write, and through Edit and Write, only the folder of a flagged agent. A read-only agent has no Edit or Write, but it can still change files through Bash. A flagged agent pushes to its own branch with git only when the message contains `#commit-push`; the runtime sets up the push credential before the run.

**What it can reach over the network.** The proxy, which forwards `/v1/` to the Anthropic API. Through Bash it can reach any network host.

**What leaves the run.** Only what the runtime sends as events: streamed output, file contents, the reply text, the working folder summary, and progress or failure messages. Output passes through a redaction step first. Any text shaped like an Anthropic key, or the exact key value, is replaced with `[redacted]`. Anything the agent sends out through its shell is not redacted.

**What never reaches the agent by design.** The Anthropic key and the GitHub App key are kept out of its environment and files, and the runtime token and lease are never given to it. They are reachable from the runtime's memory and the metadata server, which the shell can reach; see the accepted exposure in [Security](security.md). Other people's sessions and other runs are not reachable through the hub; the agent's folder holds only its own session's files. A write token is in the clone's configuration only for a run that asks for a push.

## 10. Live updates

Browsers stay connected to the hub over a WebSocket, one per project.

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant H as Hub
    participant DB as Database

    B->>H: connect /api/v1/ws/projects/{id}?since=N (session cookie)
    H->>H: check login, membership, origin
    H->>DB: events after N
    H-->>B: replay the saved events
    loop live
        H-->>B: new saved events, in sequence
        H-->>B: live-only events (streamed output, progress)
        H-->>B: heartbeat every 25 s
    end
    H-->>B: membership re-check every 30 s, removed members are closed
```

- Saved changes (messages, tasks, decisions, membership, runs, sessions) go into `project_events` with a sequence number, in the same transaction as the change. Reconnecting browsers replay from their last sequence number.
- Live-only changes (streamed text, progress) are sent but not saved. A browser that was disconnected misses them.
- Events about a private session go only to its owner, in replay and live.
- The socket is closed with code 1008 if the origin is not allowed, the login is missing, or the person is not a member.
- The browser sends nothing over the socket. All writes use ordinary requests.

## 11. Run states and timeouts

```mermaid
stateDiagram-v2
    [*] --> queued: message or turn saved
    queued --> accepted: runtime exchanges its lease
    accepted --> running: first progress or output
    running --> completed: completed event
    accepted --> completed: completed event
    queued --> failed: dispatch refused after retries
    accepted --> failed: failed event, or sweeper
    running --> failed: failed event, or sweeper
    queued --> cancelled: a person cancels
    accepted --> cancelled: a person cancels
    running --> cancelled: a person cancels
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

| Limit | Value | Enforced by |
|---|---|---|
| Lease lifetime | 10 minutes | Hub: a lease must be exchanged within it |
| Runtime token lifetime | 45 minutes | Hub: checked on every event |
| Dispatch attempts | 3, with a short pause | Hub, background thread |
| Start timeout (queued or accepted with no activity) | 15 minutes | Sweeper |
| Heartbeat timeout (running, no activity) | 5 minutes | Sweeper |
| Maximum run length | 40 minutes after creation | Sweeper |
| Agent time limit | 25 minutes (`RUN_TIMEOUT_SECONDS`) | Runtime |
| Service request timeout | 30 minutes | Cloud Run and the hub's HTTP client |
| Heartbeat from the runtime | Every 30 seconds | Runtime |
| Outbox worker interval | 5 seconds by default, 3 in production | Hub |
| Instances | 1 warm, at most 3; one run per instance | Cloud Run |

A cancelled run stops at its next heartbeat, within 30 seconds, when the hub refuses the event with `run_finished`.

## 12. What happens when something fails

| Failure | What happens |
|---|---|
| Hub cannot reach the runtime service | Retried 3 times. If still failing, the sweeper fails the run after 15 minutes with "The agent did not start in time." |
| Exchange refused (lease used, expired, or wrong execution) | The run stops with no events. The sweeper fails it later. |
| Secret cannot be read | `failed` with `secret_unavailable`. The agent is not started. |
| Repository cannot be read | `failed` with the reason from GitHub, shortened and without the token. |
| Agent errors or times out | `failed` with a code. Partial output is already shown. |
| Runtime stops mid-run (instance replaced) | No more events. The sweeper fails the run after about 5 minutes without a heartbeat. |
| Hub restarts mid-run | A run the service already received keeps going, and its events are stored when the hub is back. If the dispatch request had not reached the service, nothing starts, and the sweeper fails the run after 15 minutes. |
| Browser disconnects | It reconnects and replays saved events. Live-only text is missed. |
| The session's state cannot be loaded | `failed` with `session_state_unavailable`. The agent is not started. |
| The session's state is refused (unsafe contents) | `failed` with `session_state_invalid`. Nothing from the archive is kept. |
| The session's state cannot be saved | `failed` with `session_state_not_saved` (or `session_too_large` when the archive is over 300 MB), and the reply is not shown. The next turn starts from the last saved state, so send the message again. After a turn that already failed, the failure's message says instead whether its work was saved. |
| The working folder summary cannot be stored | The turn still completes. A warning is logged, and the panel keeps the previous summary. |
| Reset email cannot be sent | The request still answers the same way. The operator sees the error in the logs. |

## 13. Trust boundaries

1. **Browser to hub.** Session cookie, CSRF protection on writes, membership checks on every project route.
2. **Hub to runtime service.** Google identity token, checked by Cloud Run; only the dispatcher account can call the service.
3. **Runtime to hub.** One-use lease for the exchange, then a 45-minute token bound to one run.
4. **Runtime to secrets and GitHub.** The service account reads two named secrets; the GitHub token covers one repository and only reads it.
5. **Agent to the rest of the world.** Its file tools are confined to its folder. Its shell is not, and it can reach the model through the proxy and any other host. Edit and Write exist only for flagged agents. Its own keys are kept out of its environment, but the shell can reach them through the runtime's memory and the metadata server.
6. **Runtime to the session bucket.** Only the runtime's service account can read or write it. Each session has one archive, saved after each successful turn and restored before the next.

The agent is the least trusted party. Repository content is untrusted input to it. Its file tools are confined to its folder and read-only unless it is flagged, but its shell is not confined, and that exposure is accepted (see [Security](security.md)).

## 14. Where to look in the code

| Concern | File |
|---|---|
| Routes | `backend/app/api/` |
| Who may see or do what | `backend/app/services/authz.py`, and the checks in `app/api/sessions.py` |
| Mentions, turns, cancel | `backend/app/services/agents.py` |
| Outbox, dispatch, sweeper | `backend/app/services/execution.py`, `execution_worker.py`, `sweeper.py` |
| Cloud Run dispatch | `backend/app/services/providers/cloud_run_service.py` |
| Leases and runtime tokens | `backend/app/services/leases.py` |
| Applying run events | `backend/app/services/runtime_events.py` |
| Session prompt | `backend/app/services/transcript.py` |
| Working folder summary (stored and read) | `backend/app/services/runtime_events.py`, `backend/app/api/sessions.py` |
| Live updates | `backend/app/api/realtime.py`, `backend/app/realtime/hub.py` |
| Runtime service and run | `runtime/collab_runtime/service.py`, `main.py` |
| Session's saved state (bucket) | `runtime/collab_runtime/session_store.py` |
| Working folder summary (built) | `runtime/collab_runtime/workspace.py` |
| Model proxy | `runtime/collab_runtime/model_proxy.py` |
| Claude Code arguments and environment | `runtime/collab_runtime/harness.py` |
| Clone, tokens, push setup and agent instructions | `runtime/collab_runtime/github.py`, `publish.py`, `secrets.py` |
| Reply files | `runtime/collab_runtime/reply_files.py` |
| Frontend pages | `frontend/src/pages/` |
| Working folder panel | `frontend/src/components/WorkspaceTree.tsx` |

## 15. Known limits

- **One hub instance.** The worker, the sweeper, the rate limiter and the realtime fan-out run in one process.
- **One run per runtime instance.** A message that arrives during a run starts a new instance if none is free, which is slower.
- **Memory depends on the saved state.** A session's conversation is saved after each turn, including a failed, timed-out or cancelled one (up to where it stopped). Before its first saved turn, the transcript's history (up to 40 turns and 20,000 characters) is the only memory.
- **Writing is opt-in.** Only agents the operator flags can change files, and a push needs `#commit-push` in the message. Never to main or master. The agent cannot open pull requests. Each push is a normal fast-forward push, so a branch that moved is not overwritten. Nothing is reviewed before it is pushed.
- **The shell is not confined.** Every agent can run shell commands, which can reach what the runtime can reach. See [Security](security.md).
- **Output is streamed as it is written.** A file's text can show in the stream before the reply is saved without it.

## 16. The run protocol in detail

This section lists every message between the hub, the runtime service and the outside services: what is sent, how it is authenticated, and what comes back. Use it when debugging a run.

### 16.1 Credentials

| Credential | Created by | Format | Lifetime | Sent as | Checked by |
|---|---|---|---|---|---|
| Dispatcher service-account key | Downloaded once from Google Cloud, stored in Render as `GCP_DISPATCHER_KEY` | Service-account JSON, base64-encoded | Until rotated | Never sent; the hub uses it to sign identity tokens | Google |
| Identity token (dispatch) | The hub, for each dispatch, refreshed when it expires | Google-signed token whose audience is the service URL | About one hour | `Authorization: Bearer` on `POST /runs` | Cloud Run IAM, which requires `run.invoker` |
| Run lease | The hub's outbox worker, for each dispatch attempt | Random URL-safe string of 32 bytes (43 characters) | 10 minutes, one use. The hub stores only its SHA-256 | `Authorization: Bearer` on the exchange, and in the dispatch body | The hub: hash match, not revoked, not expired, not used, bound to this execution, repository allowed |
| Runtime token | The hub, when the lease is exchanged | HS256 JWT signed with `RUNTIME_TOKEN_SECRET`. Claims: `sub` = invocation ID, `aud` = `collab-runtime`, `iss` = `collab-hub`, `iat`, `exp` | 45 minutes | `Authorization: Bearer` on every event | The hub: signature, audience, issuer, expiry and subject |
| GitHub App JWT | The runtime, for each run | RS256 JWT signed with the App's private key. Claims: `iss` = App ID, `iat` = now minus 60 s, `exp` = now plus 540 s | About 9 minutes from signing | `Authorization: Bearer` on the token request | GitHub |
| GitHub installation token | The runtime, for each run | Token returned by GitHub, limited to one repository with read-only contents | About one hour | `Authorization: basic` header on git commands (16.7) | GitHub |
| GitHub write token | The runtime, for a run of a flagged agent whose message contains `#commit-push`, before the agent starts | Token returned by GitHub, limited to one repository with contents write | About one hour | `Authorization: basic` header in the clone's git config, which the agent can read (16.7) | GitHub |
| Anthropic API key | Stored in Secret Manager; read by the runtime for each run | `sk-ant-…` key | Until rotated | Added by the proxy as `x-api-key` on each request to Anthropic | Anthropic |
| Secret Manager access | Cloud Run gives the service its account (`agent-runtime`) through the metadata server | Google access token, obtained automatically | Short-lived | Secret Manager API calls | IAM: `secretAccessor` on the two secrets |
| Session bucket access | Cloud Run gives the service its account (`agent-runtime`) through the metadata server | Google access token, obtained automatically | Short-lived | Cloud Storage API calls | IAM: `storage.objectAdmin` on the session bucket |
| Browser session | The hub, at sign-in | Opaque token in an HttpOnly cookie; the hub stores its hash | 24 hours idle, 14 days in total | Cookie | The hub |
| CSRF token | The hub, as the `ns_csrf` cookie | Random value | Same as the session | `X-CSRF-Token` header on writes | The hub: must match the cookie |

### 16.2 Dispatch: hub to runtime service

```
POST {RUNTIME_SERVICE_URL}/runs
Authorization: Bearer <identity token>
Content-Type: application/json

{"execution_name": "service/<invocation id>/<32 hex characters>",
 "lease": "<43-character lease>"}
```

- **Timeouts:** connect, write and pool 20 seconds each; read 1,800 seconds, because the response comes when the run ends.
- **Retries:** connection errors, `5xx`, `408` and `429` are retried, up to three attempts in all, with pauses of 2 and then 4 seconds. A `409` counts as delivered, because the service already has that execution running. Other `4xx` responses are logged and not retried.
- **What Cloud Run checks first:** the identity token's signature and audience, and that the caller has `run.invoker` on the service. Anything else is refused before the request reaches the runtime.
- **Response when the run ends:** `200 {"exit_code": <n>}`.
- **Service errors:** `400 {"detail": "invalid_request"}` for missing fields, bad JSON or a body over 16 KB; `409 {"detail": "already_running"}`; `404` for other paths.

The dispatch request runs in a background thread, so the hub's worker does not wait for the run.

### 16.3 Exchange: runtime to hub

```
POST {HUB_BASE_URL}/api/v1/internal/executions/exchange
Authorization: Bearer <lease>
Content-Type: application/json

{"execution_name": "<the execution name from the dispatch>"}
```

Success, `200`:

```json
{
  "invocation_id": "<uuid>",
  "prompt": "<the message; on a session's first turn, the transcript followed by the message>",
  "message": "<the message alone>",
  "session_id": "<uuid, or null for a channel mention>",
  "agent_handle": "claude",
  "harness": "claude_code",
  "runtime_token": "<HS256 JWT, 45 minutes>",
  "runtime_expires_in": 900,
  "repository": "owner/name",
  "ref": "main",
  "can_write": false,
  "push_requested": false
}
```

`repository`, `ref` and `session_id` are `null` where they do not apply. `can_write` is true only for an agent the operator flagged, on a branch other than `main` or `master`. `push_requested` is true only when that flagged agent's message contains `#commit-push`.

Refusals, with the body `{"detail": "<code>"}`:

| Status | Codes | Meaning |
|---|---|---|
| 401 | `invalid_lease`, `lease_revoked`, `lease_expired` | The lease is unknown, replaced by a newer attempt, or too old. |
| 409 | `lease_used` | The lease was already exchanged. |
| 409 | `run_not_active` | The invocation has already finished. |
| 409 | `execution_not_bound` | The hub has not recorded the execution yet. The runtime treats this as a refusal. |
| 409 | `execution_mismatch` | The execution name is not the one the lease was bound to. |
| 409 | `repository_not_allowed` | The repository is not on `GITHUB_ALLOWED_REPOS`. Refused before the lease is used. |

The runtime does not retry these refusals. It retries a transient failure for about 90 seconds: a connection error, a `5xx`, `408` or `429`, or a `403` that isn't JSON from the hub (an edge answering while the hub redeploys).

On success the hub marks the lease used and the invocation `accepted`. A refusal stops the run with exit code 3, and nothing is reported, because there is no runtime token to report with.

### 16.4 Events: runtime to hub

```
POST {HUB_BASE_URL}/api/v1/internal/executions/events
Authorization: Bearer <runtime token>
Content-Type: application/json

{"sequence": 3, "type": "output", "text": "..."}
```

| Type | Fields | Limits |
|---|---|---|
| `started` | none | |
| `progress` | `text`: a stage line | 20,000 characters |
| `heartbeat` | none | Sent every 30 seconds, the first at 30 seconds, until the run finishes |
| `output` | `text`: a complete piece of the agent's text | 20,000 characters, redacted |
| `file` | `name`, `content` | Name: letters, digits, dots, dashes and underscores, starting with a letter or digit, up to 120 characters. Content: up to 100,000 characters |
| `workspace` | `file_count`, `total_bytes`, `files`, `changes`, `diff`, `diff_truncated` | Session turns only. Up to 2,000 files, 500 changes and 100,000 characters of diff. Each change is `added`, `changed` or `removed`. Ignored for channel runs. |
| `model` | `text`: the model the CLI started with | Up to 60 characters of letters, digits, dots, dashes and brackets; anything else is ignored. Sent once, after the CLI starts. It replaces the run's requested model. |
| `message` | `text`: the reply | 20,000 characters. A longer reply is shortened with a note. |
| `completed` | none | |
| `failed` | `code`, `message` | Code up to 60 characters, message up to 500 |

Responses:

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"duplicate": false}` | Stored and applied. |
| 200 | `{"duplicate": true}` | This sequence number was already stored. Nothing changes. |
| 401 | `{"detail": "invalid_runtime_token"}` | Missing, wrong, expired, or for another invocation. |
| 404 | `{"detail": "run_not_found"}` | No such invocation. |
| 409 | `{"detail": "run_finished"}` | The run has ended. The runtime stops the agent. |
| 422 | validation error | A field is missing, too long or does not match its rule. |

Sequence numbers start at 0 and go up by one. The runtime counts a sequence only after a successful send, so a retry sends the same number again, and the hub drops the duplicate.

Retries: a connection error or `5xx` is retried, up to three attempts in all, with pauses of 2 and then 4 seconds. A `4xx` is not retried: the run stops at once with exit code 4. If every attempt fails, the run also stops with exit code 4.

What the hub does with each event:
- Records the sequence number and type in `run_events`, for every event, including heartbeats.
- `started`, `progress`, `output` and `heartbeat` update the run's activity time. `progress` and `output` are published live, and their text is not saved.
- `file` saves the file, up to five per run. A repeated name or a sixth file is ignored.
- `workspace` saves the session turn's working folder summary (file list, changes and diff) as one row for the session. It is not published live.
- `message` saves the reply as a channel message or as a session message, and publishes it.
- `completed` and `failed` set the final status, and publish the change.

### 16.5 Model calls: Claude Code to proxy to Anthropic

Claude Code sends ordinary Messages API requests to `ANTHROPIC_BASE_URL`, which is the proxy:

```
POST http://127.0.0.1:<port>/v1/messages
x-api-key: held-by-runtime        (a placeholder)
<the CLI's other headers and JSON body, unchanged>
```

The proxy:
1. Refuses any path that does not start with `/v1/`, with `404`.
2. Drops the CLI's `authorization`, `x-api-key`, `host`, `content-length`, `connection`, `accept-encoding` and `transfer-encoding` headers.
3. Adds `x-api-key: <the real key>`.
4. Sends the request to `https://api.anthropic.com` with the same path and body, and streams the response back as it arrives. Its headers are passed on except `content-length`, `transfer-encoding`, `connection` and `content-encoding`.
5. On a connection failure, answers `502 {"detail": "model service unavailable"}`, with nothing about the request.

### 16.6 Reading the CLI's output

The runtime reads the CLI's standard output one line at a time, as JSON:
- An `assistant` line: its text blocks are joined. The text is redacted and sent as an `output` event.
- A `result` line: its `result` field becomes the final text. Its `is_error` flag, or a subtype other than `success`, makes the run a failure.
- Any other line is ignored.

Output is capped at 1,000,000 bytes. After the cap, the runtime sends one notice, `[output truncated: limit reached]`, and drops the rest. The CLI's error output is kept in a temporary file, and only its last 300 characters are used on failure, after redaction. The CLI is stopped if it runs past `RUN_TIMEOUT_SECONDS` (default 1,500), with the code `timeout`.

### 16.7 Repository: runtime to GitHub

1. **Token request**

   ```
   POST https://api.github.com/app/installations/{installation id}/access_tokens
   Authorization: Bearer <GitHub App JWT>
   Accept: application/vnd.github+json
   X-GitHub-Api-Version: 2022-11-28

   {"repositories": ["<repository name>"], "permissions": {"contents": "read"}}
   ```

   The expected answer is `201` with `{"token": "..."}`. Anything else is a refusal.

2. **Probe** (`git ls-remote`). An empty result means the repository has no commits. That is not an error: the run goes on, and the agent is told there are no files.
3. **Clone** (`git clone --depth 50 --single-branch --branch <ref> https://github.com/<owner>/<repo>.git <folder>`). The token is sent as a header, `http.extraHeader=Authorization: basic base64("x-access-token:<token>")`. The credential helper and the askpass program are disabled, terminal prompts are off, and the command times out after 120 seconds. Error text is cleaned of the token before it is used.

**Push (flagged agents, with `#commit-push` only).** Before the agent starts, the runtime requests a write token for the repository and writes the push credential into the clone's git config, along with the commit author and `core.hooksPath=/dev/null`:

```
git config http.https://github.com/.extraheader "Authorization: basic <base64 of x-access-token:TOKEN>"
git config user.name "NatyaSutra agent"
git config user.email agent@natyasutra.invalid
git config core.hooksPath /dev/null
```

The agent then commits and pushes with its own git, for example `git push origin HEAD:refs/heads/<branch>`. The runtime does not commit or push after the run. It refuses to set up a push for `main` and `master`. Nothing in the runtime checks file names or links in the agent's commits. A refused push is reported by git to the agent, not forced.

### 16.8 Secrets: runtime to Secret Manager

The runtime reads `projects/<GCP_PROJECT_ID>/secrets/anthropic-api-key/versions/latest` and `projects/<GCP_PROJECT_ID>/secrets/github-app-key/versions/latest`, with the credentials of the service account. The value is decoded as UTF-8 and stripped of surrounding whitespace. It is kept in memory only.

### 16.9 Requests the service accepts

| Path | Method | Response |
|---|---|---|
| `/runs` | `POST` | Described in 16.2 |
| `/healthz` | `GET` | `200 {"status": "ok"}` |
| any other | any | `404` |

The service never logs request bodies, because they contain the lease. It logs the method and path only.
