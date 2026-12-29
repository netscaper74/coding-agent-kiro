# Repo Agent: Kiro in VS Code, grounded in your repositories

Developers keep working in **VS Code**. The **Kiro** agent runs inside it through the Agent
Client Protocol (ACP) and writes code and tests with Kiro's models. Before it writes, it asks
a **knowledge server** for the relevant code, existing tests and the approved **coding
standards**: hybrid search over **MongoDB Atlas** (Vector Search + Atlas Search) with
**Voyage AI** embeddings, filtered to what that developer may see. A **merge to main** in
GitLab updates that knowledge within seconds.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img alt="Architecture: VS Code with the ACP bridge and local Kiro CLI, the MCP knowledge server, the sync worker fed by GitLab webhooks, Voyage AI, MongoDB Atlas and the Kiro service" src="docs/architecture-light.svg" width="100%">
</picture>

## Components

| Part | Where | What it does |
|---|---|---|
| **VS Code + ACP Client extension** | developer machine | Chat panel; spawns `kiro-cli acp` and shows Kiro's edits for approval (`formulahendry.acp-client`, community extension) |
| **Kiro CLI** (`kiro-cli acp`) | developer machine | The Kiro agent, signed in with the developer's Kiro account; calls Kiro's models and our MCP server |
| **`.kiro/` in each repo** | the repository | MCP server config (URL, repo pin, token from env), steering ("look things up first, cite clauses"), standards-check hook |
| **agent-api** (knowledge server) | compose, `:8000` | `/mcp` tools and prompts, permission-aware retrieval, telemetry, console API. Also keeps the optional OpenAI-compatible `/v1` for Continue |
| **sync** | compose, `:8001` | `/hooks/gitlab` webhook receiver, diff-based incremental ingest from the last synced commit, 10-minute safety-net poll |
| **web-ui** | compose, `:8080` | Monitoring console: adoption, quality and evals, latency, cost, knowledge freshness and sync, permissions, audit |
| **proxy** (profile `https`) | compose, `:443` | Caddy HTTPS front door. Kiro accepts plain HTTP only for localhost |
| **Voyage AI** | API | `voyage-code-4` embeddings for code, clauses and queries; `rerank-2.5` |
| **MongoDB Atlas** | cluster | Knowledge base with Vector Search + Atlas Search indexes, sync state, usage events, eval runs, audit |
| **Kiro service** | AWS | Kiro's models write the code; model policy and spend in the Kiro console |

**Why Voyage, Vector Search and Atlas Search stay:** Kiro on its own only sees the folder that
is open. The knowledge layer adds search across every indexed repo and the standards library,
meaning-based search (Voyage + Vector Search), exact identifier and clause search (Atlas
Search), permission filtering, sync on merge, and telemetry.

## MCP tools and prompts (`/mcp`)

All read-only, all filtered to the caller's access scopes. `X-Repo-Agent-Repos` (set in
`.kiro/settings/mcp.json`) pins the default repository.

| Tool | Use |
|---|---|
| `search_code` | Find existing code by meaning or identifier |
| `find_tests` | Existing tests for a symbol or file, or examples of the repo's test style |
| `standards_for` | Clauses for a language and constructs (`python`, `["sql","logging"]`) |
| `search_standards` | Free-text search over the standards |
| `repo_overview` | README, structure, languages, main classes/functions |
| `get_file` | File content with line numbers, including files not open locally |
| `list_repos` | Repositories visible to the caller |

Prompts (show up as commands in MCP clients): `generate-tests`, `review-against-standards`,
`explain-repo`.

## Quick start (local demo)

Prerequisites: Docker with Compose v2; a MongoDB Atlas cluster (M0 works; allow your IP under
Network Access); a Voyage AI key; VS Code; Kiro CLI installed and signed in (`kiro-cli login`).

```bash
cp .env.example .env            # MONGODB_URI, VOYAGE_API_KEY (OpenAI not needed for Kiro)
docker compose up -d --build
docker compose logs -f sync     # wait for "Search indexes ready"
```

Then, on the developer machine:

```bash
# 1. VS Code: install the ACP extension and add "Kiro Agent" (token = your Repo Agent token)
python3 scripts/kiro_setup.py vscode --token dev-alice-7f3k2

# 2. Check everything end to end
python3 scripts/kiro_setup.py doctor --server http://localhost:8000 --token dev-alice-7f3k2 \
        --repo-dir sample-repos/payments-svc
```

3. Open `sample-repos/payments-svc` in VS Code (it already has `.kiro/`), open the ACP panel,
   pick **Kiro Agent**, and ask: *"Where are journal entries validated, and which rules apply?"*
4. Console: http://localhost:8080, admin token `admin-demo-4x8p6`. Optional demo data:
   `docker compose run --rm seed`.

Change the tokens in `config/users.yaml` before showing this to anyone outside your team.

## Connecting a real GitLab repository

1. **Index it.** Add it to `config/sources.yaml`:
   ```yaml
   - name: billing-api
     source: gitlab
     project: platform/billing-api      # path or numeric id
     branch: main
     access_scope: ["group:platform"]   # or "gitlab:platform" with IDENTITY_MODE=gitlab
   ```
   and set `GITLAB_URL` / `GITLAB_TOKEN` (read-only service account: `read_api`,
   `read_repository`). Restart `sync` or call `POST /sync?repo=billing-api` with an admin token.
2. **Sync on merge.** In GitLab: *Settings → Webhooks*, URL `https://<PUBLIC_HOST>/hooks/gitlab`,
   secret token = `GITLAB_WEBHOOK_SECRET`, trigger *Push events* (branch filter `main`). Each push
   reads only the files changed since the last synced commit (compare API), re-embeds them and
   removes deleted ones. A force-push or very large diff falls back to a full scan, which still
   re-embeds only files whose blob changed.
3. **Add `.kiro/` to the repo** and commit it:
   ```bash
   python3 scripts/kiro_setup.py install-template --repo-dir ~/src/billing-api \
           --repo billing-api --server https://repo-agent.example.com
   ```
4. **Standards in GitLab too (optional):** give the standard `source: gitlab`, `project`, `path`
   in `sources.yaml`; edits to it are picked up by the same webhook.

CI alternative to the webhook: a job on `main` that runs
`curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" https://<host>/sync?repo=billing-api`.

## Production notes

- **HTTPS:** `docker compose --profile https up -d` starts Caddy for `PUBLIC_HOST`. Use
  `CADDY_TLS=you@example.com` for Let's Encrypt (public DNS), `internal` for Caddy's own CA
  (developer machines must trust it), or mount your corporate certificate. Point
  `.kiro/settings/mcp.json` and the GitLab webhook at the HTTPS host.
- **Identity:** `IDENTITY_MODE=gitlab` lets developers use their own GitLab token (`read_api`)
  as the bearer token. Their GitLab groups become access scopes `gitlab:<group/path>`, so
  permissions follow real group membership. `GITLAB_ADMINS` lists console admins. Results are
  cached for `IDENTITY_CACHE_SECONDS`.
- **Workspace trust:** keep the Kiro workspace trusted (the default). In an untrusted workspace
  Kiro skips MCP servers from config files and runs no hooks; the doctor flags the untrusted flag.
- **The VS Code bridge** is a community extension, not a Kiro product: have security review it.
  Pin a tested Kiro CLI version; ACP behaviour differs between Kiro CLI harness versions.
- **Data boundaries:** code context reaches Kiro's models (AWS) and Voyage AI; embeddings and
  telemetry live in Atlas. No prompt or code text is logged unless `LOG_PROMPTS=true`.

## Evaluation

`scripts/kiro_eval.py` runs `eval/questions.yaml` through real Kiro, headless:

```bash
KIRO_API_KEY=ksk_... python3 scripts/kiro_eval.py --server https://repo-agent.example.com \
        --admin-token admin-demo-4x8p6
```

Each question runs in a fresh temporary workspace that holds only the `.kiro/` template with
that user's token, so Kiro can reach code only through the MCP tools. The server scores every
answer against the MCP calls Kiro made: used the tools, retrieved the expected file, cited it,
named the expected clauses, and never touched a forbidden repo. Results appear on the console's
Quality page. API keys must be enabled in the Kiro admin console. The default command is
`kiro-cli chat --no-interactive --trust-all-tools`; override it with `KIRO_EVAL_CMD` to match
your Kiro CLI version.

## Monitoring

The console reads Atlas. With Kiro, per-request model tokens, cost and accept/reject come
from Kiro's own admin console, because Kiro's models do the generation. Our console shows
who searched what (by IDE, including `kiro`), latency per stage, results hidden by
permissions, knowledge freshness with the last sync trigger (`webhook`, `poll`, `manual`) and
commit per repo, eval runs, and the audit log.

## Optional: Continue path

`continue/config.yaml` still works against `/v1` (OpenAI behind agent-api, with automatic
retrieval and full token/cost monitoring). Set `OPENAI_API_KEY` to use it. The console's
"Run eval now" button also uses this path.

## Development

```bash
pip install -r requirements.txt pytest
pytest -q
```

Tests cover chunking, retrieval filters, the MCP tools and prompts, repo pinning and Kiro
tagging, diff-based sync (git and the GitLab compare API), webhook matching and the sync
service, GitLab identity, eval scoring, and the setup doctor and eval runner against a live
agent-api with a stand-in Kiro CLI. Atlas, Voyage and Kiro themselves are stubbed.

Layout: `codeagent/api` (knowledge server: mcp, retrieval, metrics, app), `codeagent/sync`
(webhook + worker), `codeagent/ingest` (sources, chunking, pipeline), `codeagent/eval`,
`kiro/template/.kiro`, `scripts/` (setup, doctor, Kiro eval), `vscode/`, `deploy/Caddyfile`,
`web-ui/`, `sample-repos/`, `standards/`, `tests/`.

## Troubleshooting

- **Kiro doesn't use the tools:** run the doctor. Check the workspace is trusted,
  `REPO_AGENT_TOKEN` is set for the agent (VS Code setting `acp.agents → env`), and the URL is
  HTTPS or localhost. Logs: `$TMPDIR/kiro-log/kiro-chat.log` (macOS).
- **401 from `/mcp`:** the token doesn't match `config/users.yaml` (or GitLab, in gitlab mode).
- **Webhook ignored:** `docker compose logs sync` says why (wrong secret, other branch, project
  not in `sources.yaml`). `GET /sync/status` (admin) shows the queue and per-repo state.
- **Console "Could not load":** `docker compose logs agent-api`; usually Atlas Network Access.
