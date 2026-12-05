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
- An issue whose body has a `Blocked by #N` line is skipped while #N is open.
  It does not hold up the rest of the queue.

## Repositories

Each repo the harness works on gets a `[repos."owner/name"]` table in
`harness.toml`. An empty table uses the shared settings. A repo can override
the base branch, build instructions, routing weights, merge settings, timeouts
and any provider setting. `max_concurrent` is shared across all repos, and a
provider outage pauses launches for all of them.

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
  e.g. `if [ -x repo/scripts/agent-setup.sh ]; then (cd repo && ./scripts/agent-setup.sh); fi`.
- **Cursor**: `"install": "./scripts/agent-setup.sh"` in `.cursor/environment.json`.
- **CI**: the workflow runs the same script.

The build prompt tells agents to update these files when they change how the
project is installed, built or tested.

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

## Setup

Requirements: Python 3.11+, the `gh` CLI logged in as an account that can
label, comment and merge on the target repo. No Python dependencies.

1. **Each target repo**
   - Create the labels `ready-for-agent`, `agent-building`, `needs-human`, `runner:vps`.
   - Have CI (GitHub Actions) run your gates on pull requests: typecheck, lint,
     build, tests. With `require_checks = true` nothing merges without a CI result.
   - If branch protection requires an approving review, the dispatcher's merge
     will be refused. Protect the branch with required status checks instead.
2. **Claude** (cloud)
   - Install the Claude GitHub App on the repo and create a cloud environment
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
5. Copy `harness.example.toml` to `harness.toml`, list your repos in it, then install the systemd unit
   from `agent-harness.service.example`.

## Commands

```
python3 -m harness -c harness.toml status      # active runs, recent results, event log
python3 -m harness -c harness.toml tick        # one pass, then exit (useful for a first test)
python3 -m harness -c harness.toml run         # the dispatcher loop (what systemd runs)
```

Notifications (issue parked, launches paused, PR merged) are sent as a
plain-text POST to `[notify].url`, which works with ntfy.

## Limits to know

- Claude's API trigger is a research preview, capped at 30 fires per hour per
  task. Claude cloud sessions expose no status API, so a Claude run shows only
  its session link until its PR appears.
- The dispatcher relies on the build agent to follow CI failures and review
  comments on its own PR. If it does not, the PR times out and is parked.
- The local runner is not sandboxed by the harness. Run the service as a
  dedicated non-root user with a token scoped to the target repo.

## Tests

```
python3 -m pytest tests
```
