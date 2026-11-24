# Status and roadmap

This page records what is built, the decisions behind it, and what comes next. The design is in [docs/](docs/); this page is the status view.

The hub is complete for the team's current use: cloud agents that answer in channels and sessions, sessions that keep their conversation and working folder between messages, and agents that can change files in their copy of a repository and push to their own branch when asked.

## Built

| Area | State |
|---|---|
| Accounts, teams, projects, membership and roles | Done |
| Password reset by emailed link (Brevo), one-use links that expire in 30 minutes | Done |
| Channels, messages (threads, edit, delete), live updates with replay | Done |
| Tasks, decisions with revisions, activity feed, audit log, search | Done |
| Cloud agents: mention and session runs on a Cloud Run service, one warm instance | Done |
| Run reliability: one-use leases, retries, cancel, stuck-run sweeper | Done |
| Progress above the message box while a run works | Done |
| Agent replies rendered as Markdown, with raw HTML not rendered | Done |
| Files returned by a run (up to five, text, downloadable by people who can see the run) | Done |
| PDF reading for agents (poppler in the runtime image, read in ranges of 20 pages) | Done |
| `@` suggestions for agents and people | Done (suggestions only; no notifications) |
| Sessions: private or shared, one turn at a time | Done |
| Sessions keep their state between messages: the repository folder and the Claude Code conversation are saved after each successful turn and restored before the next | Done |
| Sessions created before saved state existed continue from their transcript on their first turn | Done |
| Sessions: project owners can send in shared sessions | Done |
| Sessions: creator, project owners and admins can delete (soft delete) | Done |
| Failed or cancelled turns show the reason under the message, with Try again | Done |
| Session screen: your messages and the agent's replies are told apart; the composer sends on Enter; the conversation follows the newest message | Done |
| Session working folder: a collapsible tree, with the last reply's changes, a filter, and the diff | Done (the tree is a snapshot after each saved turn) |
| Agents with the write flag can edit files in their copy; they push to their own branch only when the message contains `#commit-push` | Done |
| Agents have a shell (Bash), which is not limited to their folder. Accepted by the team; see Decisions | Done |
| Model key held by a proxy in the runtime, never in the agent's file tools | Done |
| Local bridge (agents on a member's machine, Codex) | Removed. Cloud agents are the only way to run an agent. |
| Render web service, Supabase database, Cloud Run runtime, Cloud Storage bucket for session state | Deployed |
| GitHub branch ruleset on `main` in the `Natyasutra` repository | Done (direct pushes to `main` blocked, the repository admin can bypass) |

## Decisions

| Decision | Reason |
|---|---|
| Hub on Render, one instance; database on Supabase in us-west-2 | Free plans, no team member installs anything. One instance keeps the in-process worker and realtime simple. |
| Agent runs on a Cloud Run service, one warm instance, one run at a time | The warm instance removes the container start. Each run starts a new Claude Code process; the session's state comes from the bucket. |
| Anthropic team API key and GitHub App key in Secret Manager | Usage belongs to the team, not a person. The model proxy keeps the Anthropic key out of the agent's environment and files. |
| **Accepted:** the agent's shell can reach the runtime's memory and the metadata server, so the two keys can be reached from a run | Bash was needed for the agent to run git and its own commands. A separate identity for the agent would close this, and it was not built. Mitigations: a spend cap on the Anthropic key, rotation if misuse is suspected, and egress controls later. |
| The agent's file tools (Read, Glob, Grep, and Edit and Write for flagged agents) are limited to its folder by permission rules | Tested in the Linux runtime image with the pinned CLI. The shell is not limited by them. |
| Only agents the operator flags can change files; a push needs the `#commit-push` trigger in the current message | An explicit request per push, decided from the current message only, so earlier turns of a session cannot trigger one. |
| The runtime refuses to push to `main` and `master`, and GitHub's branch ruleset blocks direct pushes to `main` | The runtime's check covers the agent's normal path; the ruleset covers the rest, since the agent's git can run anything. |
| The session's state is saved to a private Cloud Storage bucket, one archive per session, expiring 60 days after its last turn | The conversation and the files need to survive instance changes and deploys. A database row is the wrong place for large binary state. |
| A session's state is saved only after a successful turn, and restored strictly (only the repository, the CLI's files and its configuration) | A failed turn cannot leave a partial or unsafe state behind. A failed save fails the turn rather than losing state silently. |
| The working folder summary (file list, changes, diff) is stored in the database; the files stay in the bucket | The summary is small and shown often. The files are large and only needed when a person opens them. |
| Files git ignores are left out of the working folder summary | They can hold local secrets, and the tree should match the diff. |
| Model `claude-haiku-5-5` by default | Cost and speed for team questions. Configurable with `CLAUDE_MODEL`. |
| Email through Brevo | Sends to any address from a verified sender address, with no domain required. |
| Session deletion is a soft delete (`deleted_at`) | The rows are kept, but every list, page, run and download hides them. The bucket object expires on its own schedule. |
| Replies render as Markdown, with raw HTML not rendered | Replies come from an AI that reads repository text, so they are treated as untrusted. |
| Long replies are shortened to 20,000 characters, and long output is sent in pieces | The hub accepts at most 20,000 characters per event. |
| Bridge removed | Cloud covers the team's needs, and the bridge doubled the code paths for agents, approvals and devices. |

## Next

Ordered by what the team is likely to need first. None of these is started.

1. **Check the live push path.** The push itself has not yet been tested end to end with `#commit-push` on a flagged agent. Run it, and fix whatever it shows.
2. **Open files from the working folder.** The tree shows names and sizes. Opening a file needs a runtime endpoint that reads one file from the saved state, with a size limit.
3. **Show the working folder while a turn runs.** It updates only after a turn is saved.
4. **Keep the keys out of the agent's reach.** Either a separate identity for the agent, or a vault the agent cannot reach (Infisical was considered). Restrict the service's network too.
5. **Erase a deleted session's state at once,** if the team needs that. Today it expires on the bucket's schedule.
6. **Mention notifications.** Members can be suggested with `@`, but they are not notified. Decide the channel (in-app, email) before building it.
7. **Usage visibility.** Show the team how many runs and tokens each agent uses, so the shared key's spend is visible.
8. **Scaling the hub.** Only needed if the team grows: a shared rate-limit store, a message bus for realtime events, and a leader election for the worker.

## Deferred

- **Conversation import and archive,** and git-aware features such as worktrees (from the original brief).
- **Hardening beyond the controls in [security](docs/security.md).**
- **Live streaming of the working folder** while a turn runs, which would need the runtime to send file changes as they happen.

## Open items

- Decide whether admins should see other people's private sessions in the session list, so they can delete them from the page. Today the API allows it, but the list shows only what the person can see.
- Decide whether `deploy/.env` (local Compose) should keep its old variable name. It must define `RUNTIME_TOKEN_SECRET` to start.
- Confirm the service's minimum instances, concurrency and maximum instances after each update (see [deployment](docs/deployment.md#35-the-service)).
- Frontend unit tests do not run in this environment (Vitest reports "failed to find the current suite"). A run on Node 22 is not confirmed. Use the type check and the build until the suite runs.
- The frontend changes since the session panel work have been type-checked and built, but not looked at in a browser on desktop and phone screens.
- Branch rules: `Natyasutra` has one. `natyasutra-collab-app` and `natyasutra-chatbot` do not, and the agents' push path there is limited only by GitHub's own rules and the runtime's checks.
- `NatyaSutra_Collaboration_Hub_Implementation_Greenfield.md` is the original brief. It is kept as history and is marked as such at its top.
