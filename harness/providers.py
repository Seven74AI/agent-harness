"""Agent launchers. Each one starts an autonomous agent and returns a reference to it.

Everything after launch is observed through GitHub (the PR, its checks, the verdict
comment), so a provider only has to know how to start a session, and whether a session
it started is still at work.

`exited(external_id)` answers that with three values, and only says what the provider
reported:
    True   the session has ended, or no longer exists
    False  it is still working
    None   the provider could not say (no status access, an outage, an unknown state)
The dispatcher uses it twice: a build that has exited without a pull request has failed,
and a follow-up that starts a new writer on the branch waits until the earlier one has
exited. `None` is never taken for either answer there.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .subscription import signed_in_token


class LaunchError(Exception):
    """The provider could not start a session (outage, auth, quota). Not the issue's fault."""

    status = None   # the HTTP status, when the provider answered with one


@dataclass
class Launch:
    external_id: str
    url: str = ""
    part_id: str = ""   # one run of an agent that keeps its id across follow-ups


class Busy(LaunchError):
    """The agent is still working on an earlier run; try again later."""


class Refused(LaunchError):
    """The provider works but refused this one request (HTTP 400, 404 or 422), e.g. it
    cannot read the pull request. Says nothing about the provider's health."""


def _post_json(url, headers, payload=None, method="POST"):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        kind = Busy if e.code == 409 else Refused if e.code in (400, 404, 422) else LaunchError
        error = kind(f"HTTP {e.code}: {detail}")
        error.status = e.code
        raise error from e
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise LaunchError(str(e)) from e


def _secret(settings, key):
    name = settings.get(key)
    value = os.environ.get(name or "")
    if not value:
        raise LaunchError(f"the environment variable named by `{key}` is not set")
    return value


class ClaudeCloud:
    """Claude Code cloud session, started through a scheduled task's API trigger."""

    name = "claude"
    follows_ci = True   # reacts to CI on its own PR; only review findings are re-fired

    def __init__(self, cfg, settings):
        self.settings = settings
        self._status_logged = {}   # cause of a failed status read -> when it was last logged

    def launch(self, prompt, pr=None):
        routine = self.settings.get("routine_id")
        if not routine:
            raise LaunchError("providers.claude.routine_id is not set")
        data = _post_json(
            f"https://api.anthropic.com/v1/claude_code/routines/{routine}/fire",
            {"Authorization": f"Bearer {_secret(self.settings, 'token_env')}",
             "anthropic-version": "2023-06-01",
             "anthropic-beta": "experimental-cc-routine-2026-04-01"},
            {"text": prompt[:65536]})
        session = data.get("claude_code_session_id")
        if not session:
            raise LaunchError(f"unexpected response: {json.dumps(data)[:300]}")
        return Launch(session, data.get("claude_code_session_url", ""))

    def follow_up(self, external_id, text):
        """Re-fire the routine so a fresh session acts on the review findings.

        Claude cloud sessions cannot be resumed, so a follow-up is a new routine fire
        whose payload is the findings; the new session pushes to the same pull request.
        Returns that new session. The routine API does not report what it cost.
        """
        return self.launch(text)

    def exited(self, external_id):
        """Whether the session has finished its work: True, False, or None when unknown.

        The routine token cannot answer this: it is "scoped to a single routine" and
        "grants no read access", and the routine API has no status call. The session
        is read instead with the Claude sign-in on this machine (the one the plan bars
        use), from the endpoint the Claude Code app itself reads:
        `GET /v1/sessions/{id}` with `anthropic-beta: ccr-byoc-2025-07-29`. That
        endpoint is not in the public API reference, so it can change without notice;
        every answer that is not understood is None, and the dispatcher then falls
        back to waiting for a quiet branch (`followup_quiet_minutes`).

        Read from live sessions (see `claude_session_exited`): the field that follows
        the work is `status_bucket`. It is `working` from the fire until the session
        has opened its pull request and ended its turn, then `review_ready`. Neither
        of the other two fields does: `session_status` reads `idle` between the turns
        of a build still in progress, and `connection_status` stays `connected` for a
        while after the work is done, until the idle machine is taken back.

        A finished session still receives its pull request's events (its `updated_at`
        moves when the PR merges) and may go back to work on one, so the answer is
        only good for the moment it is given.

        Set `session_status = false` under [providers.claude] to never ask.
        """
        if not external_id or self.settings.get("session_status", True) is False:
            return None
        token = signed_in_token(self.settings.get("credentials_file"))
        if not token:
            return self._status_unread("no sign-in", "Claude is not signed in on this machine")
        try:
            data = _post_json(
                f"https://api.anthropic.com/v1/sessions/{external_id}",
                {"Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01",
                 "anthropic-beta": SESSION_BETA}, method="GET")
        except LaunchError as e:
            # Also a 404: a sign-in on another account cannot see the session at all,
            # which says nothing about whether it is still working.
            return self._status_unread(f"HTTP {e.status}" if e.status else "unreachable",
                                       str(e)[:200])
        return claude_session_exited(data)

    STATUS_LOG_EVERY = 3600

    def _status_unread(self, cause, why):
        """Log that a session's status could not be read, and answer None.

        Nothing else shows it: the answer is None, and follow-ups quietly wait for a
        quiet branch instead. One line an hour per cause, not one per session and
        pass. `why` is the provider's reply; the sign-in token is never in it.
        """
        now = time.monotonic()
        last = self._status_logged.get(cause)
        if last is None or now - last >= self.STATUS_LOG_EVERY:
            self._status_logged[cause] = now
            print(f"claude: session status not read, so follow-ups wait for a quiet branch "
                  f"(followup_quiet_minutes): {why}", flush=True)
        return None


SESSION_BETA = "ccr-byoc-2025-07-29"


def claude_session_exited(data):
    """Read one `GET /v1/sessions/{id}` reply; None unless it is unambiguous.

    Seen on this account's routine sessions, as (session_status, status_bucket):
      building            idle or running, working
      pull request open   idle, review_ready   (connected at first, disconnected later)
    Anything else, such as a bucket not seen yet, is not guessed at.
    """
    if not isinstance(data, dict):
        return None
    status, bucket = data.get("session_status"), data.get("status_bucket")
    if bucket == "working" or status in ("running", "requires_action"):
        return False
    if status == "archived" or (status == "idle" and bucket == "review_ready"):
        return True
    return None


class CursorCloud:
    """Cursor (now Grok Build) cloud agent, started through the Cloud Agents API (v1).

    Unlike a Claude session, the agent stops once its run is done: it does not watch
    its pull request. The dispatcher sends it follow-up runs instead (CI failures,
    review findings), and asks the API which PR it opened.
    """

    name = "cursor"
    one_run_at_a_time = True   # the API refuses a follow-up while a run is active (409)

    def __init__(self, cfg, settings):
        self.cfg = cfg
        self.settings = settings

    def launch(self, prompt, pr=None):
        repo = {"url": f"https://github.com/{self.cfg.repo}"}
        if pr:
            repo["prUrl"] = f"https://github.com/{self.cfg.repo}/pull/{pr}"
        else:
            repo["startingRef"] = self.cfg.base_branch
        payload = {"prompt": {"text": prompt}, "repos": [repo], "autoCreatePR": pr is None,
                   "skipReviewerRequest": True}
        if self.settings.get("model"):
            payload["model"] = {"id": self.settings["model"]}
            params = self.settings.get("model_params") or {}
            if params:  # e.g. a reasoning-effort setting; ids come from GET /v1/models
                payload["model"]["params"] = [{"id": k, "value": v} for k, v in params.items()]
        data = self._call("/v1/agents", payload)
        agent = data.get("agent") or {}
        if not agent.get("id"):
            raise LaunchError(f"unexpected response: {json.dumps(data)[:300]}")
        return Launch(agent["id"], agent.get("url", ""))

    def _call(self, path, payload=None, method="POST"):
        try:
            return _post_json(
                self.settings.get("api_url", "https://api.cursor.com") + path,
                {"Authorization": f"Bearer {_secret(self.settings, 'api_key_env')}"},
                payload, method)
        except Busy as e:
            # 409 is `agent_busy` while a run is going, but also `agent_archived`: the
            # agent was archived or has expired and will never take a run again.
            if "agent_archived" in str(e):
                error = Refused(str(e))
                error.status = e.status
                raise error from e
            raise

    def follow_up(self, external_id, text):
        """Start a new run of the same agent, with its conversation and workspace.

        Raises Busy while an earlier run is still going (HTTP 409 agent_busy): the API
        allows one active run per agent, so two runs can never write at once. Raises
        Refused when the agent is gone (404 agent_not_found, 409 agent_archived).
        The returned launch keeps the agent id and carries the new run id, so that
        run can be priced on its own.
        """
        data = self._call(f"/v1/agents/{external_id}/runs", {"prompt": {"text": text[:65536]}})
        run = data.get("run") if isinstance(data, dict) else None
        part = run.get("id") if isinstance(run, dict) else ""
        return Launch(external_id, part_id=str(part or ""))

    def usage(self, external_id):
        """Billed usage for every run of this agent (`GET /v1/agents/{id}/usage`)."""
        data = self._call(f"/v1/agents/{external_id}/usage", method="GET")
        if not isinstance(data, dict):
            raise LaunchError("unexpected usage response")
        return data

    def find_pr(self, external_id):
        """Number of the pull request the agent's latest run opened on this repo, or None."""
        try:
            _agent, run = self._latest_run(external_id)
        except LaunchError:
            return None
        prefix = f"https://github.com/{self.cfg.repo}/pull/"
        for branch in (run.get("git") or {}).get("branches") or []:
            url = branch.get("prUrl") or ""
            if url.lower().startswith(prefix.lower()) and url[len(prefix):].isdigit():
                return int(url[len(prefix):])
        return None

    def _latest_run(self, external_id):
        """(agent, its latest run) as the API reports them; the run is {} before the first."""
        agent = self._call(f"/v1/agents/{external_id}", method="GET")
        agent = agent.get("agent", agent)
        run_id = agent.get("latestRunId")
        if not run_id:
            return agent, {}
        run = self._call(f"/v1/agents/{external_id}/runs/{run_id}", method="GET")
        return agent, run.get("run", run)

    def exited(self, external_id):
        """Whether the agent's latest run has ended: True, False, or None when unknown.

        "Execution status lives on runs": `GET /v1/agents/{id}` names `latestRunId`,
        and `GET /v1/agents/{id}/runs/{runId}` reports `status`: CREATING, RUNNING or
        WAITING_FOR_BACKGROUND_WORK while the run is active, and FINISHED, ERROR,
        CANCELLED or EXPIRED once it has ended. An agent that was deleted (404
        agent_not_found) or archived (agent_archived) has exited too: nothing of it
        is running. Only those two error codes say so. Any other 404 (a wrong
        `api_url`, a path the API has retired, run_not_found) is not an answer about
        the agent, and taking it for "exited" would fail every Cursor build.
        """
        try:
            agent, run = self._latest_run(external_id)
        except LaunchError as e:
            text = str(e)
            gone = (e.status == 404 and "agent_not_found" in text) or "agent_archived" in text
            return True if gone else None
        if agent.get("status") == "ARCHIVED" or run.get("status") in self.ENDED:
            return True
        if run.get("status") in self.ACTIVE:
            return False
        return None

    ACTIVE = ("CREATING", "RUNNING", "WAITING_FOR_BACKGROUND_WORK")
    ENDED = ("FINISHED", "ERROR", "CANCELLED", "EXPIRED")


class LocalRunner:
    """An agent CLI run on this machine, in a fresh clone, for issues that need the VPS."""

    name = "local"

    def __init__(self, cfg, settings):
        self.cfg = cfg
        self.settings = settings
        self._procs = {}

    def launch(self, prompt, pr=None):
        command = self.settings.get("command")
        root = self.settings.get("workdir")
        if not command or not root:
            raise LaunchError("providers.local needs `command` and `workdir`")
        work = os.path.join(root, f"run-{int(time.time() * 1000)}")
        log_path = work + ".log"
        try:
            os.makedirs(root, exist_ok=True)
            subprocess.run(["gh", "repo", "clone", self.cfg.repo, work], check=True,
                           capture_output=True, text=True, timeout=600)
            if pr:
                subprocess.run(["gh", "pr", "checkout", str(pr)], cwd=work, check=True,
                               capture_output=True, text=True, timeout=300)
            log = open(log_path, "w")
            proc = subprocess.Popen(
                [part.replace("{prompt}", prompt) for part in command],
                cwd=work, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        except (OSError, subprocess.SubprocessError) as e:
            detail = getattr(e, "stderr", "") or str(e)
            raise LaunchError(f"local launch failed: {detail.strip()[:300]}") from e
        self._procs[str(proc.pid)] = proc
        return Launch(str(proc.pid), log_path)

    def exited(self, external_id):
        """Whether the process has ended. Always known: it runs on this machine."""
        proc = self._procs.get(external_id)
        if proc is not None:
            return proc.poll() is not None
        try:  # launched by an earlier daemon process: fall back to /proc
            with open(f"/proc/{external_id}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] == "Z"
        except (OSError, IndexError):
            return True


KINDS = {"claude": ClaudeCloud, "cursor": CursorCloud, "local": LocalRunner}


def build_all(cfg):
    providers = {}
    for name, settings in cfg.providers.items():
        if name not in KINDS:
            raise ValueError(f"unknown provider `{name}` (expected one of {sorted(KINDS)})")
        providers[name] = KINDS[name](cfg, settings)
    return providers
