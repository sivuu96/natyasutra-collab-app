# Security and privacy

This page covers what the hub protects, who can reach what, the controls in place, and what is still missing. It describes the system as it is deployed: a hosted hub, cloud agent runs, and a small team.

## 1. What is worth protecting

| Asset | Why it matters |
|---|---|
| Team conversations, tasks, decisions | The team's work. Some of it is private (sessions). |
| Accounts and sessions | Access to projects. |
| Anthropic API key | Spend, and access to the team's usage. Lives only in Secret Manager. |
| GitHub App private key | Read access to the allowed repositories. Lives only in Secret Manager. |
| Dispatcher service-account key | Can sign requests that run agents. Lives only in Render. |
| Runtime lease and runtime token | Let one run call the hub. Each is for one invocation and expires. |
| Repository contents | Read by agents during a run. Not stored after it. |

## 2. Trust boundaries

```
Browser ──(cookie + CSRF)──▶ Hub ──(identity token, then lease; bearer runtime token)──▶ Runtime (Cloud Run service)
                              │                                                          │
                              │ dispatcher key                                           │ runtime SA
                              ▼                                                          ▼
                        signs the identity token                       Secret Manager, GitHub, Anthropic
```

- **Browser to hub.** Session cookie, CSRF check on writes, project membership on every project route.
- **Hub to Cloud Run.** The hub signs each run request with the dispatcher account's identity token. Cloud Run accepts only callers holding the `run.invoker` role on the runtime service, so the service is private. The dispatcher account cannot read secrets.
- **Files returned by the agent.** The agent returns files in its reply rather than writing them. A file is text, checked by name and size by both the runtime and the hub, and only people who can see its run can download it. Downloads are sent as plain-text attachments with `nosniff`, so the browser never renders them.
- **Runtime to hub.** The runtime has no account. It holds one lease, exchanges it once, and then uses a 45-minute token for its own invocation.
- **Runtime to secrets, GitHub and the session bucket.** The runtime's account (`agent-runtime`) can read two named secrets and read and write the session bucket. The GitHub token it creates covers one repository: read-only for clones, or write for a run of an agent the operator flagged that asks for a push with `#commit-push`. The write token is written into the session's clone, so the agent can read it.

## 3. Threats and controls

| Threat | Control |
|---|---|
| Stolen session cookie | HttpOnly cookies, secure cookies in production, idle timeout (24 hours by default), absolute timeout (14 days). Tokens are stored as hashes. |
| Cross-site request forgery | Double-submit token: the `ns_csrf` cookie must match the `X-CSRF-Token` header on every write. Runtime endpoints use bearer credentials instead. |
| Password guessing | Login is limited to 30 attempts per IP and 10 per email in 15 minutes. Registration is limited per IP. Passwords are hashed with argon2. Sign-up is closed by default. |
| A user reads another team's project | Every project route checks membership and returns 404 for non-members. Agent identity never grants access. |
| A user reads a private session | Private sessions return 404 to anyone but the owner, in the REST API and in live events. |
| A replayed or reused run lease | One use, 10-minute lifetime, stored as a hash, revoked when a newer attempt starts, bound to the execution. |
| A run impersonating another run | Runtime tokens name one invocation and are verified on every event. |
| A run starting for the wrong repository | The hub checks the repository against `GITHUB_ALLOWED_REPOS` and refuses before the lease is used. |
| A run writing to the repository | Read-only by default. Only agents the operator flags can change files, and their edit tools are limited to the clone and denied inside `.git`. A push needs the `#commit-push` trigger in the message; then the write token is requested, and the runtime refuses `main` and `master`. GitHub's branch rules block direct pushes to `main` (see the deployment guide). |
| A run escaping its workspace | Edit, Write and the search tools are limited to the run's folder. The shell is not limited (see known limitations). The folder is removed at the end of each turn. The run user is not root, and the image has no credentials. |
| Secrets leaking into logs or chat | Secrets come from Secret Manager at run time. The Anthropic key is held by the runtime's proxy and never enters the agent's process. The runtime redacts the key and `sk-ant-…` patterns from output. Logs never include message bodies or credentials. |
| Agent reading or writing outside its folder | Read, search, edit and write tools are limited by permission rules to the run's folder, tested on Linux with the pinned CLI. Reads and searches outside it are refused. The shell (`Bash`) is not limited by these rules, so it can reach files outside the folder. See known limitations. |
| A runaway agent | Runtime timeout of 25 minutes; the sweeper fails a run after 40 minutes at most, and fails silent runs after 5 minutes. A person can stop a run. |
| A replayed or duplicated event | Each event has a sequence number, stored once. A finished run refuses further events. |
| Injection through repository content | Read and search tools are limited to the run's folder. Edit and Write exist only for agents the operator flags. The agent has a shell, which is not limited, so a document the agent reads can try to make it run commands. Earlier turns are labelled as history, not instructions. This reduces, but does not remove, the risk. |
| Keys reached through the shell | Accepted by the team (see known limitations). The Anthropic key and the GitHub App key are in the runtime's memory and reachable through the metadata server. Mitigations: a monthly spend cap on the Anthropic key, and rotating the keys if misuse is suspected. |
| Malicious Markdown in a reply | Replies render as Markdown with raw HTML not rendered, images shown as text, links opened in a new tab, and unsafe link targets removed. |
| Malicious file returned by an agent | Each file is plain text, at most 100 KB, with a safe name. Downloads are attachments with `nosniff`. |
| Stolen dispatcher key | It can sign requests that run agents, which costs money. Rotate it (see [deployment](deployment.md#5-operating-the-hub)) and keep it only in Render. |
| A forgotten password | Reset links are random, stored only as a hash, valid for 30 minutes and usable once. A new request cancels older links. The request answer is the same whether or not the account exists. A reset ends every session. |
| Security headers | Content-Security-Policy, `X-Frame-Options: DENY`, `nosniff`, a strict referrer policy, and HSTS in production. |

## 4. Authentication

- Registration and login create a server-side session. The browser holds an opaque token in a cookie; the hub stores its hash.
- Sessions end after 24 hours without use or 14 days in total, whichever is first.
- Logging out ends the session. Setting a password from the operator shell, or completing an emailed reset, ends every session for that account.
- Passwords use argon2 through the `argon2-cffi` library. No custom cryptography.

## 5. Authorisation

| Role | Can |
|---|---|
| Owner | Everything in the project, including role changes and deleting members. |
| Admin | Add, change and remove members, except owners (only an owner can make or remove an owner). Attach any agent, cancel any run, close any session. |
| Member | Post, create tasks and decisions, attach their own agents, start sessions, cancel their own runs. |
| Viewer | Read the project. |

Agent owners can cancel runs on their agents. Session owners are the only people who can send turns in their session.

## 6. Conversation privacy

- **Channels** are visible to every project member.
- **Private sessions** are visible only to their owner. Other members get 404, not 403, so the session's existence is hidden. Their events are not sent to other members, live or on replay.
- **Shared sessions** can be read by every project member, and they show a notice to say so. The session's owner and the project's owners can send turns. Only the owner can change visibility. The owner or an admin can close it. The creator, project owners and admins can delete it; a deleted session is hidden everywhere, but its rows are kept. Private sessions are visible and writable only to their owner.
- **Audit records** never contain message bodies.
- **Runs** send their events to the hub only. Output text is live-only: it is streamed to the people viewing the session and is not stored, except as the final reply.
- **Working folder.** A session's working folder summary (its file list, the changes and the diff) is stored with the session and is visible to the same people as the session's transcript. Files git ignores are not in it. Its contents are not stored in the database, except the diff.
- **Saved state.** Each session's repository folder and conversation files are kept in a private Cloud Storage bucket for 60 days after the last turn. Only the runtime's service account can reach the bucket. Deleting a session in the hub hides it, but does not remove the bucket object: the object expires with the lifecycle rule, and the bucket keeps deleted objects for 7 more days. See [deployment](deployment.md#310-session-state-bucket).

The agent's reply is stored in the channel or the session transcript, like any message. Anyone who can read the channel or the shared session can read the reply.

## 7. Agent safety rules

- An agent runs only when someone asks for it in a project where it is attached. Attaching is the owner's consent for that project.
- Cloud agents work on a copy of one repository. Only agents the operator flags can change files, and a flagged agent pushes to its own branch only when the message contains `#commit-push`. The team accepted a trade-off: the agent has a shell that is not limited to its folder, and the shell can reach the runtime's memory and the Google metadata server, so the Anthropic key and the GitHub App key can be reached from it. Mitigations: branch rules on `main` (set on GitHub), a token per run limited to one repository and expiring within an hour, a spend cap on the Anthropic key, and rotating the keys if misuse is suspected. An agent can also reach any network host through its shell.
- Repositories must be on the allow-list. Adding one is an operator action, and the GitHub App must be installed on it.
- Agents see only their session's own conversation, its saved working folder, and the prompt. They have no access to other sessions, other channels, or the rest of the hub.
- A session's saved state is the only thing that carries over between its turns: the repository folder and the CLI's conversation files, in the session's own bucket object.

## 8. Audit

The audit log records: account and membership changes, project and channel creation, agent attach, run requests and cancels, session creation, visibility changes, closing, and denied actions. Each entry records who, what, when, the target, and the request id. It does not record message bodies or credentials.

## 9. Operator access

Operators reach the hub through the Render shell and the Supabase dashboard. Both are protected by their own accounts. Operators should use a strong, unique password and two-factor authentication on Render, Supabase, Google Cloud and GitHub.

The Supabase Data API must stay closed (see [deployment](deployment.md#database-supabase)). The hub's own database user is the only one that should read the tables.

## 10. Known limitations

These are known and accepted for a small trusted team. Each must be addressed before the hub is used by people outside the team or at larger scale.

- **One instance.** The rate limiter, realtime fan-out and execution worker are in-process. Scaling out needs a shared rate-limit store, a message bus for realtime events, and a single leader for the worker.
- **Dispatch retries.** A run request that reaches the service after a lost response is refused as a duplicate (`409`), because the service remembers which executions are running. A lease that is used a second time is refused as well. See [execution](components/execution.md#cloud-run-service-provider).
- **Long-lived dispatcher key.** The hub holds a service-account key. Workload identity would remove the key; this needs a platform change.
- **The shell is not confined.** The agent's shell can read the runtime's memory and the metadata server, so the Anthropic key and the GitHub App key are reachable from a run. Any file the shell can read can also be sent to any host. The team accepted this. The durable fixes are to keep the keys out of the runtime's reach (a separate identity for the agent, or a vault the agent cannot reach) and to restrict the service's outbound network. Neither is built.
- **No outbound network controls on runs.** The service has general network access, so restrict it with egress controls before running untrusted repositories.
- **Pushes need no review.** A flagged agent's change goes straight to its branch when the message asks for a push. Branch rules on `main` do not cover agent branches. The runtime refuses `main` and `master`, and agents never open pull requests, but a bad change can reach the agent's branch and must be reviewed there.
- **The runtime's own checks on commits are gone.** Commits and pushes are made by the agent's git, so the runtime no longer refuses protected file names or symbolic links in a commit. An agent could commit a secret file to its branch if asked.
- **Prompt injection.** The agent reads repository text and replies to people. A document can try to change the agent's behaviour or its answer. Confined tools limit the damage, and a flagged agent can push a bad change to its branch, so the agent's replies and pushes should be treated as suggestions, not verified facts.
- **No review of agent replies.** Replies are not checked before they are shown. Anyone reading a reply should check claims that matter.
- **Free-plan hosting.** Render and Supabase free plans sleep or pause and have no automatic backups. See [deployment](deployment.md#known-limits).
- **A failed turn is kept as far as it got.** A turn that failed, timed out or was cancelled is saved up to where it stopped, including any files the agent changed. Cancelling a turn does not undo its work. This is a functional behaviour, not a security control.
- **Deleted sessions keep their saved state for a while.** The hub hides a deleted session at once, but its bucket object expires 60 days after its last save, and the bucket keeps deleted objects for 7 days. A deletion that must erase the state at once needs a separate step.
- **Email dependency.** Password reset depends on Brevo and a verified sender address. If email is not configured, reset requests are refused with a clear message, and operators reset passwords with `scripts.manage set-password`.

- **Subscription OAuth credential.** The agents may run on a subscription OAuth token instead of an API key. Anthropic's terms
  ([Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)) limit that to ordinary individual use by the
  account holder and bar routing other people's requests through plan credentials. Use it only while one person, the account holder, sends
  the prompts. The token lasts about a year and cannot be revoked from the hub; to revoke it, sign out the sessions in the Claude account
  settings. The agent's shell cannot read it: the CLI only holds a placeholder.

## 11. Reporting a problem

Report security problems to the project owner directly, not in a channel. Do not paste secrets, tokens or private conversations into an issue or a message. If a secret may have leaked, rotate it first (see [deployment](deployment.md#5-operating-the-hub)), then report.
