# agent-harness

A small dispatcher that turns GitHub issues into merged pull requests using
autonomous coding agents. It runs on a VPS, launches agents in the vendors'
clouds (Claude Code, Cursor) or locally on the VPS, and tracks every run in
one place.

The dispatcher does only what the agents do not do themselves:

1. **Watch** each configured repo for open issues labelled `ready-for-agent`.
2. **Route** each issue to a provider (weighted random, or forced by label).
3. **Launch** an agent with the issue text. The agent implements it and opens a PR.
4. **Gate** the PR: wait for CI to pass, then launch an independent review by
   a different provider.
5. **Merge** when CI is green and the reviewer approves. Otherwise hand the
   issue to a human.

Everything after launch is observed through GitHub (the PR, its checks, a
verdict comment), so both providers are tracked the same way.

**Status:** the dispatcher logic is covered by tests against fakes. It has not
yet been run against the real GitHub, Claude and Cursor services; do a first
`tick` on a throwaway issue before enabling the service.

## Run lifecycle

```
ready-for-agent ──launch──> building ──PR opened──> pr_open ──CI + review──> merged
                               │                       │
                     no PR in time              closed / stuck / too many rounds
                               │                       │
                     retry, then ─────────────────> needs-human
```

- A build that ends without a PR is retried up to `max_attempts`, then parked.
- A PR that is closed, not merged within `pr_timeout_minutes`, or still not
  approved after `max_review_rounds` is parked with the `needs-human` label.
  Re-add `ready-for-agent` to start over.
- A provider outage (auth, quota, HTTP error) does not count against the
  issue. Launches pause for `pause_minutes` and you are notified.
- A review with no verdict after `review_timeout_minutes` is requested again,
  and counts as a round.
- An issue whose body has a `Blocked by #N` line, or that GitHub's own "blocked by"
  relation ties to an open issue, is skipped while that issue is open. It does not hold
  up the rest of the queue.

## Repositories

Each repo the harness works on gets a `[repos."owner/name"]` table in
`harness.toml`. An empty table uses the shared settings. A repo can override:

| Key in the repo's table | Overrides |
|---|---|
| `base_branch`, `instructions` | branch PRs target, build instructions |
| `bmad` | build BMad epics and stories (see below) |
| `weights`, `fallback` | routing |
| `review_enabled`, `review_provider`, `max_review_rounds` | review |
| `merge_method`, `require_checks` | merge |
| `max_attempts`, `build_timeout_minutes`, `pr_timeout_minutes`, `review_timeout_minutes` | retries and timeouts |
| `providers.<name>` | any provider setting, e.g. the repo's own Claude task |

`max_concurrent` is shared across all repos, and a provider outage pauses
launches for all of them. An unknown key stops the harness at startup.

Adding a repo means: a table in the config, the labels and CI on the repo (step 1
below), and access for each provider (steps 2 and 3).

## Settings kept in the target repo

Configuration is split in two, by who should be able to change it:

| | Where | Changed by |
|---|---|---|
| Build environment: runtime version, install and test commands | files in the repo | agents, in the PR that needs the change |
| Build guidance: instructions for the agent, base branch | `.agent-harness.toml` in the repo | agents or you, by PR |
| Policy: merge rules, CI requirement, review, routing, tasks and tokens | `harness.toml` on the VPS | you only |

`.agent-harness.toml` is optional and is read from the repo's default branch
each time a build starts:

```toml
base_branch = "main"
instructions = """
- Use the bmad-build-auto skill to implement the issue.
- Node version is pinned in .nvmrc.
"""
```

Its instructions are added to those in `harness.toml`. Any other setting in
the file is ignored and reported in the event log, so a pull request can never
change the rules it is merged under.

For the build environment, keep one setup script in the repo (for example
`scripts/agent-setup.sh`) and have every environment call it:

- **Claude**: the cloud environment's setup script only calls the repo's script,
  e.g. `if [ -x <repo-name>/scripts/agent-setup.sh ]; then (cd <repo-name> && ./scripts/agent-setup.sh); fi`.
- **Cursor**: `"install": "./scripts/agent-setup.sh"` in `.cursor/environment.json`.
- **CI**: the workflow runs the same script.

The build prompt tells agents to update these files when they change how the
project is installed, built or tested.

## BMad epics and stories

BMad (v7) can keep its tickets in GitHub Issues: an epic is an issue labelled `epic`,
its stories are sub-issues, prerequisites are "blocked by" relations, and a status label
(`backlog`, `in-progress`, `review`) says where each ticket is. With `bmad = true` on a
repo, the harness builds straight from that:

| You do | The harness does |
|---|---|
| Put `ready-for-agent` on an **epic** | Builds its open stories, in the epic's order, each once the issues it is blocked by are closed. The epic itself is never built. |
| Put `ready-for-agent` on one **story** | Builds that story only. |

- Each story is one build and one pull request, with the normal CI, review and merge.
  The build prompt carries the story and its epic's text.
- Stories with no open prerequisite run in parallel, up to `max_concurrent`. To force
  an order, give the later story a prerequisite (`after` in BMad).
- Status labels follow the build: `in-progress` at launch (on the epic too, for its first
  story), `review` when the pull request opens, none when it merges and the story closes.
- A story labelled `hitl` (a person does part of the work) or `needs-human` is left
  alone, and the epic gets one comment naming the stories that wait on you. Re-add
  `ready-for-agent` on a parked story to retry it.
- When every story is merged the harness comments on the epic, notifies you and removes
  its `ready-for-agent` label. It does not close the epic: BMad leaves that to you,
  after the closure check.

Setup, per repo:

1. In the repo, ask the BMad product owner to set up the ticket store and choose
   GitHub. This writes `_bmad/custom/ticketing-store-config.toml` and creates the labels.
   Commit that file.
2. Have the epic and its stories published (BMad offers this once the breakdown is agreed).
3. Set `bmad = true` in the repo's table in `harness.toml`.

Agents work from a clone of the repo. If stories point at planning files (UX, architecture)
under BMad's output folder, that folder must be committed, not gitignored, or the agent
has only the issue and epic text to go on. BMad's own board picks up the harness's label
changes at its next tracker sync.

Label names come from `[labels]` (`epic`, `hitl`, `backlog`, `in_progress`, `review`) if
your tracker mapping differs from BMad's defaults.

## Routing

| Label on the issue | Runs on |
|---|---|
| none | cloud provider drawn from `[routing].weights` |
| `agent:claude` / `agent:cursor` | that provider |
| `runner:vps` | the local runner on this machine |

The review goes to a provider that did not build the PR (`review.provider = "other"`).

## How the review verdict works

The reviewer is told to post one PR comment ending with
`harness-verdict: approve <token>` or `harness-verdict: request_changes <token>`.
The token is random, generated per review, and tied to the reviewed commit, so
a verdict cannot be forged by the build agent or reused after a new push. The
dispatcher itself performs the merge, with the reviewed commit SHA.

`[review.verdict_authors]` adds a second check: per reviewing provider, the
GitHub accounts whose verdict is accepted (for Cursor, `cursor[bot]`). A
comment with the right token from any other account is ignored. A provider
that comments under your own account, as Claude does, cannot be told apart
from the build agent this way, so leave it unlisted and it is checked by token
only.

## Approval by a GitHub App

GitHub does not let an account approve its own pull request, and cloud agents
usually push under your account. To keep "require an approving review" in
branch protection, give the dispatcher a GitHub App to approve with:

```toml
[approval]
app_id = "000000"
installation_id = "00000000"
key_path = "/etc/agent-harness/reviewer-app.pem"
```

When CI is green and the reviewer's verdict is `approve`, the dispatcher posts
an approving review as the App on the reviewed commit, then merges. The App
key stays on the VPS and no agent sees it, so a build agent cannot approve or
merge its own work. The App needs the "Pull requests: write" permission, and
`openssl` must be installed on the VPS.

## Setup

Requirements: Python 3.11+, the `gh` CLI logged in as an account that can
label, comment and merge on every target repo. No Python dependencies.

1. **Each target repo**
   - Create the labels `ready-for-agent`, `agent-building`, `needs-human`, `runner:vps`,
     and `agent:claude` / `agent:cursor` if you want to force a provider on an issue.
   - Have CI (GitHub Actions) run your gates on pull requests: typecheck, lint,
     build, tests. With `require_checks = true` nothing merges without a CI result.
   - If branch protection requires an approving review, configure `[approval]`
     (see below); otherwise the dispatcher's merge is refused.
2. **Claude** (cloud)
   - Install the Claude GitHub App on each repo and create a cloud environment
     that can build the project (setup script, secrets).
   - At claude.ai/code, create a scheduled task with all your repos selected,
     an **API trigger**, and this saved prompt:
     `Carry out the task described in the routine-fire-payload block. It is the full assignment from the agent harness.`
   - Put its id in `[providers.claude]` as `routine_id`, and its token in the
     environment variable named by `token_env`. Every repo uses this task by
     default.
   - A repo that needs its own cloud environment gets its own task: create it
     with only that repo selected, and set `providers.claude` in the repo's
     table. Each task has its own token, so use a separate variable.
3. **Cursor** (cloud)
   - Connect GitHub in Cursor, configure the cloud agent environment
     (`.cursor/environment.json`, secrets), and create an API key.
   - Put the key in the environment variable named by `api_key_env`.
4. **Local runner** (optional): the `command` in `[providers.local]` runs in a
   fresh clone under `workdir`. The agent CLI must be logged in for the service user.
5. Copy `harness.example.toml` to `harness.toml` and list your repos in it.
6. Put the secrets in an environment file readable only by the service user,
   then install the systemd unit from `agent-harness.service.example`.

## Commands

```
python3 -m harness -c harness.toml status      # active runs, recent results, event log
python3 -m harness -c harness.toml tick        # one pass, then exit (useful for a first test)
python3 -m harness -c harness.toml run         # the dispatcher loop (what systemd runs)
python3 -m harness -c harness.toml resume      # lift a launch pause after fixing its cause
```

The config path can also come from the `HARNESS_CONFIG` environment variable.

Notifications (issue parked, launches paused, PR merged) are sent as a
plain-text POST to `[notify].url`, which works with ntfy.

## Web dashboard

`python3 -m harness -c harness.toml web` serves a read-only dashboard: dispatcher
health, builds in flight with their stage (build, CI, review, merge) and links
to the agent session and pull request, recent results, a per-provider
comparison, and the event log. It refreshes every 10 seconds.

It reads the dispatcher's database and nothing else: it cannot start, stop or
change anything, and it holds no secrets. It listens on `127.0.0.1:8787` by
default and refuses to listen on a public address unless
`HARNESS_DASHBOARD_PASSWORD` is set.

To publish it (for example on `build.example.com`):

1. Install `agent-harness-web.service.example` as a systemd unit and start it.
2. Put a reverse proxy in front, with TLS and a login. With Caddy:

   ```
   build.example.com {
       basic_auth {
           you <hash from `caddy hash-password`>
       }
       reverse_proxy 127.0.0.1:8787
   }
   ```

The dashboard shows issue titles, session links and error messages, so keep
it behind a login even though it is read-only.

## Model and effort

The harness does not choose the model for cloud agents; each provider does:

- **Claude**: the model and effort are set in the scheduled task (Edit, then the
  model selector in the prompt box). Every build and review started through that
  task uses them.
- **Cursor**: `providers.cursor.model` and `model_params` in the config; without
  them the account default is used.
- **Local runner**: flags in `providers.local.command`, e.g. `"--effort", "medium"`.

## Limits to know

- Claude's API trigger is a research preview, capped at 30 fires per hour per
  task. Claude cloud sessions expose no status API, so a Claude run shows only
  its session link until its PR appears.
- The Cursor integration targets the Cloud Agents API v1 (public beta). Cursor
  was being renamed when this was written, so names in its dashboard may differ.
- The dispatcher relies on the build agent to follow CI failures and review
  comments on its own PR. If it does not, the PR times out and is parked.
- The local runner is not sandboxed by the harness. Run the service as a
  dedicated non-root user with a token scoped to the target repo.

## Tests

```
python3 -m pytest tests
```
