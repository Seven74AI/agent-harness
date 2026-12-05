"""Agent launchers. Each one starts an autonomous agent and returns a reference to it.

Everything after launch is observed through GitHub (the PR, its checks, the verdict
comment), so a provider only has to know how to start a session.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


class LaunchError(Exception):
    """The provider could not start a session (outage, auth, quota). Not the issue's fault."""


@dataclass
class Launch:
    external_id: str
    url: str = ""


def _post_json(url, headers, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise LaunchError(f"HTTP {e.code}: {detail}") from e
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

    def __init__(self, cfg, settings):
        self.settings = settings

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

    def exited(self, external_id):
        return False


class CursorCloud:
    """Cursor cloud agent, started through the Cloud Agents API (v1)."""

    name = "cursor"

    def __init__(self, cfg, settings):
        self.cfg = cfg
        self.settings = settings

    def launch(self, prompt, pr=None):
        repo = {"url": f"https://github.com/{self.cfg.repo}"}
        if pr:
            repo["prUrl"] = f"https://github.com/{self.cfg.repo}/pull/{pr}"
        else:
            repo["startingRef"] = self.cfg.base_branch
        payload = {"prompt": {"text": prompt}, "repos": [repo], "autoCreatePR": pr is None}
        if self.settings.get("model"):
            payload["model"] = {"id": self.settings["model"]}
            params = self.settings.get("model_params") or {}
            if params:  # e.g. a reasoning-effort setting; ids come from GET /v1/models
                payload["model"]["params"] = [{"id": k, "value": v} for k, v in params.items()]
        data = _post_json(
            self.settings.get("api_url", "https://api.cursor.com") + "/v1/agents",
            {"Authorization": f"Bearer {_secret(self.settings, 'api_key_env')}"}, payload)
        agent = data.get("agent") or {}
        if not agent.get("id"):
            raise LaunchError(f"unexpected response: {json.dumps(data)[:300]}")
        return Launch(agent["id"], agent.get("url", ""))

    def exited(self, external_id):
        return False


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
