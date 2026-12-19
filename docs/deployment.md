# Deployment

The production hub is three hosted pieces, plus the runtime image that agent runs use:

| Piece | Where | What it does |
|---|---|---|
| Hub: API, web app, WebSocket, worker | Render web service, from `deploy/Dockerfile` | Serves everything, runs migrations on start, sends agent runs to the runtime. |
| Database | Supabase PostgreSQL | All state. |
| Agent runs | Google Cloud Run service `collab-agent-runtime-service`, project `natyasutra-agents`, region `us-west1` | Runs one agent invocation at a time, from the runtime image. One warm instance is kept running. |
| Runtime image | Artifact Registry, repository `agent-runtime` | The image the service runs. |
| Secrets | Google Secret Manager | Anthropic API key and GitHub App private key. |
| Session state | Google Cloud Storage bucket `natyasutra-agent-sessions`, region `us-west1` | Each session's saved repository folder and conversation files. See section 3.10. |

Serving the UI from the same address as the API keeps sign-in and live updates simple: no cross-origin cookies. TLS certificates are automatic on Render. Secure cookies are on by default in production.

The steps are in order: database, Render, first accounts, Google Cloud, then operation. Do Google Cloud before you expect agents to answer.

## Cost and limits

Render's free plan and Supabase's free plan cost nothing, but they have limits that matter:

- **Render web service (free):** spins down after 15 minutes without inbound traffic. Waking it takes about a minute. The disk is temporary; the hub keeps everything in PostgreSQL, so that is safe. Monthly free instance hours are limited, and one always-on instance uses most of them. Check Render's current plan limits before relying on them.
- **Supabase (free):** projects **pause after a week of inactivity**. Data is kept, but the hub is down until someone restores the project in the dashboard. Storage is capped, and there are **no automatic backups** (see "Backups" below).
- **Google Cloud:** the agent service keeps one instance running all the time (`min-instances=1`), which is billed at Cloud Run's idle rate, plus the run time of each agent run. The image and secrets have small storage charges. Check GCP's pricing for your region and set a budget alert on the project. If the always-on instance costs more than the speed it buys, set `--min-instances 0`: runs then start a new instance, and the first message after a quiet period is slower.

Plan limits change. Check the Render, Supabase and Google Cloud pricing pages before you rely on them.

## Database (Supabase)

Create a Supabase PostgreSQL project in the region closest to the Render service (Render uses Oregon, so choose **us-west-2**). Keep the database password somewhere safe.

**Connection string.** Use the **Session pooler** URI from Supabase (**Connect > Session pooler**):

`postgresql://postgres.<project-ref>:<password>@aws-<n>-<region>.pooler.supabase.com:5432/postgres?sslmode=require`

- Use the **Session pooler on port 5432**. The direct connection (`db.<project-ref>.supabase.co`) is IPv6-only, and Render cannot reach it.
- Do not use the Transaction pooler (port 6543) unless you also set `prepare_threshold=None` in the app. The app does not do this today.
- If the password contains special characters such as `@`, URL-encode them (`@` becomes `%40`).
- Set this value as `DATABASE_URL` in Render (**Environment**). Never commit it.

**Row-level security (required).** Supabase's Data API exposes tables in the `public` schema to the `anon` and `authenticated` roles by default. The hub's tables are in `public`. After the first deploy has created them, run this in the Supabase SQL editor as the `postgres` role:

```sql
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', r.tablename);
  END LOOP;
END $$;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM anon, authenticated;
```

The hub connects as `postgres`, which keeps access. Confirm that `set role anon; select count(*) from users;` is refused.

**Moving an existing database.** Dump with `pg_dump -Fc --no-owner --no-privileges`, restore with `pg_restore --no-owner --no-privileges --exit-on-error` into the new project, compare row counts and `alembic_version`, apply the security SQL above, and update `DATABASE_URL`. Use a PostgreSQL 17 client or newer for the dump, to match the server.

**Backups.** The free plan has no automatic backups. Export with `pg_dump` on a schedule and keep the files somewhere you control. Paid plans include daily backups.

## 1. Deploy the hub on Render

1. In Render, choose **New > Blueprint** and select this repository. Render reads `render.yaml`.
2. Set the variables marked "set in the dashboard" (see the configuration reference below). At least `DATABASE_URL`, `GCP_DISPATCHER_KEY`, `RUNTIME_SERVICE_URL` and `GITHUB_ALLOWED_REPOS`.
3. Deploy. Migrations run before the server starts. If a migration fails, the new version does not start, and Render keeps the previous version serving. Check the deploy logs.
4. Open `https://<service>.onrender.com/health` (should say `ok`) and `/ready` (should say the database is up).

Every push to `main` deploys, because `autoDeploy` is on.

## 2. Create the first accounts

Registration is closed in the deployed configuration (`ALLOW_REGISTRATION=false`). Create accounts from the server:

1. Run it from your own machine, as described in *Running operator commands* below. Render's free plan has no Shell.
2. Run, once per person:

   ```sh
   python -m scripts.manage create-user --email you@example.com --name "Your Name"
   ```

   It asks for a password twice, without echoing it.
3. Sign in, create a team and a project, and add teammates by their email. They must already have an account.

To reopen registration, set `ALLOW_REGISTRATION` to `true` in Render, and set it back to `false` when you're done.

**Password reset email.** People can reset a forgotten password from the sign-in page, which emails a link. This uses Brevo, which needs no domain:

1. Create a Brevo account (brevo.com). Its free plan allows about 300 emails a day.
2. In Brevo, go to Senders & IP, then Senders, and add the sender address, for example `natyaaiteam@gmail.com`. Brevo emails a verification link to that address; click it.
3. Create an API key (SMTP & API, then API keys) with permission to send email.
4. In Render, set `EMAIL_API_KEY` to the key (secret) and `EMAIL_FROM` to the verified sender, for example `NatyaSutra <natyaaiteam@gmail.com>`.

Until these are set, the reset form reports that email is not set up. The hub never logs the address or the link.

Forgotten password:

```sh
python -m scripts.manage set-password --email you@example.com
```

This ends every session for that account.

### Running operator commands

Operator commands (`scripts.manage`, `scripts.create_cloud_agent`) need the production database. Render's free plan has no Shell, so run them from your own machine:

1. Get the `DATABASE_URL` value from Render (**Environment**). It contains the database password: do not paste it into chat or save it in a file.
2. In PowerShell, in the `backend` folder, run the command in a temporary container, with the URL set for that command only:

```powershell
docker run -it --rm -e DATABASE_URL="<paste the URL>" -v "<path>\backend:/app" -w /app python:3.11-slim sh -c "pip install -q -r requirements.txt && python -m scripts.manage create-user --email you@example.com --name 'Your Name'"
```

Use `-it` for commands that ask for a password. The container is removed afterwards. Clear the PowerShell history if the URL was typed there.

## 3. Google Cloud setup (agent runs)

Agent runs need this section. Without it, a mention stays queued until the sweeper fails it.

The names below are the ones the hub expects by default. Change them only together with the configuration.

### 3.1 Project and APIs

Use a Google Cloud project, for example `natyasutra-agents`. Enable these APIs: Cloud Run, Artifact Registry, Secret Manager, IAM, and Cloud Logging.

Set a budget alert on the project before you start, so a runaway run cannot cost much unnoticed.

### 3.2 Artifact Registry and the runtime image

```sh
gcloud artifacts repositories create agent-runtime --repository-format=docker --location=us-west1
gcloud auth configure-docker us-west1-docker.pkg.dev
docker build -f runtime/Dockerfile -t us-west1-docker.pkg.dev/<project>/agent-runtime/collab-agent-runtime:<tag> .
docker push us-west1-docker.pkg.dev/<project>/agent-runtime/collab-agent-runtime:<tag>
```

The image includes `poppler-utils`, which the agent's read tool needs for PDFs. Build from the repository root. Note the image **digest** that `docker push` prints (`sha256:...`). Use the digest when you create or update the service, so it runs exactly the image you tested. A placeholder digest in the command will fail.

### 3.3 Secrets

Create two secrets in Secret Manager:

| Secret | Contents |
|---|---|
| `anthropic-api-key` | The credential the agents use: an Anthropic API key, or a subscription OAuth token from `claude setup-token` (starts `sk-ant-oat`). The runtime detects which by its prefix. |
| `github-app-key` | The private key (PEM) of the GitHub App. |

Never put either value in a file in the repository, in Render, or in chat.

### 3.4 Service accounts and roles

Two service accounts, each with the least access it needs:

| Account | Roles | Used by |
|---|---|---|
| `agent-runtime` | `roles/logging.logWriter`; `roles/secretmanager.secretAccessor` on **only** `anthropic-api-key` and `github-app-key`; `roles/storage.objectAdmin` on the session bucket **only** | The running service. It runs as this account. |
| `agent-dispatcher` | `roles/run.invoker` on the service, and nothing else | The hub, to send each run to the service. |

The person who deploys the service needs `roles/run.admin` and `roles/iam.serviceAccountUser` on `agent-runtime`, to attach that account to the service.

The default compute service account should have no roles on this project.

### 3.5 The service

Create the service with the runtime account, the pinned image digest, and the settings below. Keep the settings as they are: concurrency 1 is what keeps one run from sharing a clone or a process with another.

```sh
gcloud run deploy collab-agent-runtime-service --region us-west1 --image us-west1-docker.pkg.dev/<project>/agent-runtime/collab-agent-runtime@sha256:<digest> --service-account agent-runtime@<project>.iam.gserviceaccount.com --no-allow-unauthenticated --min-instances 1 --max-instances 3 --concurrency 1 --cpu 2 --memory 8Gi --timeout 1800 --set-env-vars "HUB_BASE_URL=https://<hub>.onrender.com,GCP_PROJECT_ID=<project>,GITHUB_APP_ID=<app-id>,GITHUB_INSTALLATION_ID=<installation-id>,SESSION_BUCKET=natyasutra-agent-sessions"
```

To change one setting on a running service without listing them all, use `--update-env-vars` (for example `--update-env-vars SESSION_BUCKET=natyasutra-agent-sessions`). Changing a setting starts a new revision, so do it when no run is active.

- `--no-allow-unauthenticated` keeps the service private. Only the dispatcher account can call it.
- `--set-env-vars` takes commas and no spaces. A space where a comma belongs joins two settings into one, and the service then fails every run.
- `--timeout 1800` is longer than the runtime's 25-minute limit.
- `--max-instances 3` caps simultaneous runs at three. A fourth simultaneous run waits for an instance to free up, and fails if none does in time.
- Check the flags against your installed `gcloud` version (`gcloud run deploy --help`).

Give the dispatcher account permission to call the service:

```sh
gcloud run services add-iam-policy-binding collab-agent-runtime-service --region us-west1 --member serviceAccount:agent-dispatcher@<project>.iam.gserviceaccount.com --role roles/run.invoker
```

Get the service's address, which goes in `RUNTIME_SERVICE_URL` (step 3.8 and section 4):

```sh
gcloud run services describe collab-agent-runtime-service --region us-west1 --format "value(status.url)"
```

Check the service's environment after deploying, to confirm each setting is separate:

```sh
gcloud run services describe collab-agent-runtime-service --region us-west1 --format "yaml(spec.template.spec.containers[0].env)"
```

### 3.6 The dispatcher key

The hub needs a key for `agent-dispatcher` to call the service. The hub uses it to sign a short-lived identity token for each run. The key itself is never sent.

1. Create a key for `agent-dispatcher` and download the JSON file.
2. Encode it on one line, for example with `base64 -w0 key.json` on Linux, or in PowerShell `[Convert]::ToBase64String([IO.File]::ReadAllBytes("key.json"))`.
3. Set the result as `GCP_DISPATCHER_KEY` in Render.
4. Delete the JSON file. Keep no copy outside Render.

If your organisation blocks key creation (the `iam.disableServiceAccountKeyCreation` policy), ask an administrator for an exception for this one account, or move the hub to a platform that can use workload identity.

### 3.7 GitHub App

Create a GitHub App with **Repository permissions: Contents, read and write**, and no other permissions. The runtime asks for read-only tokens unless a run is for an agent flagged for writing and its message asks for a push, so read-only agents still only read. Install it only on the repositories agents should read. Note the App ID and the installation ID, set them on the service (step 3.5), and store the private key as `github-app-key` (step 3.3).

When you change an App's permissions, the installation's owner must accept the change: GitHub shows it under the installation's settings as a pending request. Until it is accepted, token requests for write access are refused, and push fails. Check the App's installation after every permission change.

Then set `GITHUB_ALLOWED_REPOS` in Render to the same repositories, as `owner/name` separated by commas. The hub refuses a run for any other repository.

### 3.8 Connect the hub to the service

In Render (**Environment**), set:

| Variable | Value |
|---|---|
| `EXECUTION_PROVIDER` | `cloud_run_service` |
| `RUNTIME_SERVICE_URL` | The address from step 3.5, with no trailing slash. |

Render redeploys. Until both are set, the hub will not start.

### 3.9 Create an agent

An operator creates an agent for a project owner or admin. The owner must already be a member of the project.

```sh
python -m scripts.create_cloud_agent --email owner@example.com --handle claude --project-slug <project-slug> --repo owner/name --ref main --dry-run
python -m scripts.create_cloud_agent --email owner@example.com --handle claude --project-slug <project-slug> --repo owner/name --ref main
```

To let an agent change files in its clone and push to its own branch, add `--write` when creating it. For an agent that already exists, turn writing on or off with the operator command, which refuses `main` and `master`:

```sh
python -m scripts.set_agent_write --handle claude --on
python -m scripts.set_agent_write --handle claude --off
```

A flagged agent pushes only when a message contains `#commit-push`. Without it, its changes stay in the session's saved state and are not pushed. Run these as described in *Running operator commands*.

Run it from your own machine, as described in *Running operator commands* below. The first command checks everything and writes nothing. The second creates the agent and attaches it to the project. The owner can then mention `@claude` in a channel or start a session with it.

### 3.10 Session state bucket

Each session's saved state is one object in a private bucket, `gs://natyasutra-agent-sessions`, in `us-west1`. The runtime reads and writes it; nothing else does. Create it once, from PowerShell:

```powershell
gcloud storage buckets create gs://natyasutra-agent-sessions --project=natyasutra-agents --location=us-west1 --uniform-bucket-level-access --public-access-prevention

gcloud storage buckets add-iam-policy-binding gs://natyasutra-agent-sessions --member=serviceAccount:agent-runtime@natyasutra-agents.iam.gserviceaccount.com --role=roles/storage.objectAdmin

Set-Content -Path lifecycle.json -Value '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 60}}]}'
gcloud storage buckets update gs://natyasutra-agent-sessions --lifecycle-file=lifecycle.json
Remove-Item lifecycle.json

gcloud storage buckets describe gs://natyasutra-agent-sessions --format="yaml(location,lifecycle_config)"
```

- **Lifecycle:** an object is deleted 60 days after it was last saved. Each turn overwrites it, so an idle session expires 60 days after its last turn.
- **Soft delete:** the bucket keeps deleted and overwritten objects for 7 days (the default). This means a deleted session's state can still be recovered for a week, and the old copies of each save are kept for a week. To remove them at once, turn soft delete off with `gcloud storage buckets update gs://natyasutra-agent-sessions --clear-soft-delete`.
- **Setting the runtime:** the service reads the bucket name from `SESSION_BUCKET` (step 3.5). Without it, sessions keep only the transcript.

Check that the runtime's account can reach the bucket:

```powershell
gcloud storage buckets get-iam-policy gs://natyasutra-agent-sessions --format="json" | ConvertFrom-Json | Select-Object -ExpandProperty bindings | Where-Object { $_.role -eq "roles/storage.objectAdmin" }
```

### 3.11 Branch rules on GitHub

Agents write only to their own branches, but a push to `main` must still be impossible for an agent. Set a branch ruleset on the repository, and do it on GitHub, not in the app:

1. Open the repository, then **Settings > Rules > Rulesets > New ruleset > New branch ruleset**.
2. Name it, for example `Protect main`, and set enforcement to **Active**.
3. Under **Target branches**, add the **default branch** (`main`).
4. Turn on **Restrict updates** (blocks direct pushes), **Block force pushes**, and **Restrict deletions**.
5. Under **Bypass list**, add **Repository admin** with **Always**, so you can still push to `main`. Do not add the GitHub App.

Check the result with `gh api repos/<owner>/<repo>/rulesets/<id>`, which should show `"enforcement": "active"`, the default branch as its target, and your bypass entry.

## 4. Configuration reference

Set these in Render (**Environment**), or in `render.yaml` where marked.

| Variable | Where | Value |
|---|---|---|
| `DATABASE_URL` | Dashboard (secret) | Supabase Session pooler URL. |
| `RUNTIME_TOKEN_SECRET` | Generated by `render.yaml` | Signs the tokens that agent runs use to call the hub. At least 32 characters in production. |
| `EXECUTION_PROVIDER` | `render.yaml`: `cloud_run_service` | Sends agent runs to the Cloud Run service. |
| `RUNTIME_SERVICE_URL` | Dashboard | The service's address (step 3.8). |
| `GCP_DISPATCHER_KEY` | Dashboard (secret) | Base64 of the dispatcher key (step 3.6). |
| `GITHUB_ALLOWED_REPOS` | Dashboard | `owner/name,owner/other`. |
| `EMAIL_API_KEY` | Dashboard (secret) | Brevo API key, for password reset emails (see below). |
| `EMAIL_FROM` | Dashboard | Sender verified in Brevo, for example `NatyaSutra <natyaaiteam@gmail.com>`. |
| `ALLOW_REGISTRATION` | `render.yaml`: `false` | Sign-up is closed by default. |
| `LOG_LEVEL` | `render.yaml`: `INFO` | Log level. |

Google Cloud settings that are not on Render: the service's image, service accounts, scaling and environment (step 3.5), and the secrets in Secret Manager.

## 5. Operating the hub

**Watching runs.** In Render, the service logs show each request. In Google Cloud, read the agent service's logs in Cloud Logging, for example:

```sh
gcloud logging read "resource.type=cloud_run_revision AND resource.labels.service_name=collab-agent-runtime-service" --project <project> --limit 50 --format "value(timestamp,textPayload)"
```

Each run logs `timing stage=...` lines, so you can see where its time went (see [runtime](components/runtime.md)). A run that never starts is failed by the hub after 15 minutes, with "The agent did not start in time."

**Updating the hub.** Push to `main`. Migrations run before the new version starts.

**Updating the runtime.** Build a new image, push it, and point the service at the new digest:

```sh
gcloud run services update collab-agent-runtime-service --region us-west1 --image us-west1-docker.pkg.dev/<project>/agent-runtime/collab-agent-runtime@sha256:<new-digest>
```

This starts a new revision, and the warm instance is replaced. A run in progress on the old instance is cut off and fails. Test with a mention in a test channel before you tell the team.

**Rotating secrets.**
- Anthropic key: add a new version of `anthropic-api-key` in Secret Manager. The next run reads the newest version. Disable the old one when you are sure.
- GitHub App key: generate a new private key in GitHub, add it as a new version of `github-app-key`, then delete the old key in GitHub.
- Dispatcher key: create a new key, set `GCP_DISPATCHER_KEY` in Render, then delete the old key in Google Cloud.
- Runtime token secret: changing it invalidates tokens of runs in progress, which then fail. Do it between runs.

**Backups.** Run `pg_dump` against the Supabase Session pooler on a schedule (for example weekly) and keep the files somewhere you control. Test a restore into a scratch database occasionally.

**Supabase pauses.** If the hub returns errors and the Supabase project shows as paused, restore it in the Supabase dashboard. Data is kept.

## 6. Run the production image on your own machine

The Compose file runs the same image as production, against a local PostgreSQL, so you can check a release before deploying it.

```powershell
# deploy/.env must contain RUNTIME_TOKEN_SECRET=<32+ random characters>
docker compose -f deploy/docker-compose.yml up --build
# open http://localhost:8080
```

Use `EXECUTION_PROVIDER=fake` here (the default), so no run reaches Google Cloud.

## Known limits

- **One hub instance.** The rate limiter, the realtime fan-out and the execution worker run in process. Two instances would fan out events to only some subscribers and could dispatch a run twice. Scaling out needs a shared store and a message bus first (see [security](security.md#10-known-limitations)).
- **Memory.** The service has 8 GiB and 2 CPUs per instance (Cloud Run needs at least 2 CPUs above 4 GiB). On Cloud Run the working folder in `/tmp` counts as memory, so a run that installs packages, builds a project or runs servers and test suites can use a lot. Runs were killed at 2 GiB, and again at 4 GiB during a Next.js build and test run ("Memory limit … exceeded"). A killed run loses that turn's work, because its state can't be saved, and the hub's retry is refused because the run's one-use lease was already spent. If it recurs, raise it with `gcloud run services update collab-agent-runtime-service --region us-west1 --memory <size> --cpu <n>`.
- **Capacity.** The service runs one run per instance, with at most three instances. A fourth simultaneous run waits for an instance to free up. If none frees up in time, the dispatch is refused, retried, and then fails after 15 minutes. A run that needs a new instance waits while Cloud Run starts one.
- **Dispatch retries.** A dispatch that cannot reach the service is retried three times, then the sweeper fails the run after 15 minutes. See [execution](components/execution.md#cloud-run-service-provider).
- **Sessions keep their state in a bucket.** A session's state is saved after each successful turn and expires 60 days after its last turn. Before a session's first saved turn, the transcript's history (up to 40 turns and 20,000 characters) is the only memory. See [runtime](components/runtime.md#saved-session-state).
- **Free plans sleep.** Render spins down after 15 minutes without traffic, and Supabase pauses after a week. Both need a manual or scheduled wake-up if the team relies on the hub being always available.
