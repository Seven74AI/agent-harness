"""Configuration: one TOML file, secrets from the environment."""

import copy
import os
import re
import tomllib
from dataclasses import dataclass, field, fields


@dataclass
class Config:
    state_dir: str
    repo: str = ""
    poll_seconds: int = 60
    max_concurrent: int = 2
    max_attempts: int = 2
    build_timeout_minutes: int = 180    # launch -> PR opened
    pr_timeout_minutes: int = 720       # PR opened -> merged
    checks_timeout_minutes: int = 60    # first "no checks" observation -> park (CI never started)
    review_timeout_minutes: int = 60    # review launched -> verdict posted
    followup_quiet_minutes: int = 30    # no session status: branch quiet this long -> follow-up
    max_review_rounds: int = 3
    pause_minutes: int = 15             # queue pause after a provider outage
    base_branch: str = "main"

    label_trigger: str = "ready-for-agent"
    label_building: str = "agent-building"
    label_needs_human: str = "needs-human"
    label_local: str = "runner:vps"

    # BMad tickets published to GitHub Issues (see README, "BMad epics and stories").
    bmad: bool = False
    label_epic: str = "epic"
    label_hitl: str = "hitl"            # a person does part of the work: never built
    label_backlog: str = "backlog"
    label_in_progress: str = "in-progress"
    label_review: str = "review"

    weights: dict = field(default_factory=lambda: {"claude": 100})
    fallback: bool = False

    review_enabled: bool = True
    review_provider: str = "other"      # a provider name, or "other" (not the builder)
    verdict_authors: dict = field(default_factory=dict)  # reviewer provider -> GitHub logins

    rerun_failed_ci: bool = True        # before telling a Cursor builder CI failed
    merge_method: str = "squash"
    require_checks: bool = True

    build_instructions: str = ""
    providers: dict = field(default_factory=dict)
    approval: dict = field(default_factory=dict)   # GitHub App that approves before merge
    notify_url: str = ""
    notify_on_merge: bool = True

    @property
    def db_path(self):
        return os.path.join(self.state_dir, "harness.db")


def load(path):
    """Return one Config per repository in the file's [repos] table."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    labels = raw.get("labels", {})
    routing = raw.get("routing", {})
    review = raw.get("review", {})
    merge = raw.get("merge", {})
    notify = raw.get("notify", {})
    top = {k: v for k, v in raw.items() if not isinstance(v, dict)}
    if not top.get("state_dir"):
        raise ValueError(f"{path}: `state_dir` is required")
    repos = raw.get("repos") or {}
    if not repos:
        raise ValueError(f"{path}: add at least one [repos.\"owner/name\"] table")
    base = Config(**top)
    for key in ("trigger", "building", "needs_human", "local", "epic", "hitl", "backlog",
                "in_progress", "review"):
        if key in labels:
            setattr(base, f"label_{key}", labels[key])
    base.weights = dict(routing.get("weights", base.weights))
    base.fallback = routing.get("fallback", base.fallback)
    base.review_enabled = review.get("enabled", base.review_enabled)
    base.review_provider = review.get("provider", base.review_provider)
    base.verdict_authors = dict(review.get("verdict_authors", {}))
    base.merge_method = merge.get("method", base.merge_method)
    base.require_checks = merge.get("require_checks", base.require_checks)
    base.build_instructions = raw.get("build", {}).get("instructions", "")
    base.providers = raw.get("providers", {})
    base.approval = raw.get("approval", {})
    base.notify_url = notify.get("url", "")
    base.notify_on_merge = notify.get("on_merge", True)
    return [_for_repo(path, base, name, overrides) for name, overrides in repos.items()]


PER_REPO = {f.name for f in fields(Config)} - {"repo", "state_dir", "providers", "poll_seconds",
                                               "max_concurrent", "pause_minutes"}


def _for_repo(path, base, name, overrides):
    """The shared settings with one repo's overrides applied."""
    if name.count("/") != 1:
        raise ValueError(f"{path}: repo `{name}` must be written owner/name")
    cfg = copy.deepcopy(base)
    cfg.repo = name
    for key, value in overrides.items():
        if key == "providers":
            for provider, settings in value.items():
                cfg.providers[provider] = {**cfg.providers.get(provider, {}), **settings}
        elif key == "instructions":
            cfg.build_instructions = value
        elif key in PER_REPO:
            setattr(cfg, key, value)
        else:
            raise ValueError(f"{path}: unknown setting `{key}` for repo `{name}`")
    for provider, weight in cfg.weights.items():
        if weight > 0 and provider not in cfg.providers:
            raise ValueError(f"{path}: {name}: weight for `{provider}` but no [providers.{provider}]")
    if "claude" in cfg.providers and not cfg.providers["claude"].get("routine_id"):
        raise ValueError(f"{path}: {name}: no Claude scheduled task: set routine_id in "
                         "[providers.claude] or in this repo's table")
    for provider, settings in cfg.providers.items():
        for key in ("token_env", "api_key_env"):
            # Never echo the value: a common mistake is to paste the secret itself here.
            if key in settings and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(settings[key])):
                raise ValueError(
                    f"{path}: {name}: providers.{provider}.{key} must be the NAME of an "
                    "environment variable (e.g. \"CLAUDE_ROUTINE_TOKEN\"), not the secret itself. "
                    "Put the secret in the environment file.")
    for provider, logins in cfg.verdict_authors.items():
        if not isinstance(logins, list) or not all(isinstance(x, str) and x for x in logins):
            raise ValueError(f"{path}: {name}: review.verdict_authors.{provider} must be a "
                             "list of GitHub logins")
    if cfg.approval:
        missing = [k for k in ("app_id", "installation_id", "key_path") if not cfg.approval.get(k)]
        if missing:
            raise ValueError(f"{path}: {name}: [approval] is missing {missing}")
        if not cfg.review_enabled:
            raise ValueError(f"{path}: {name}: [approval] needs review enabled; without a "
                             "review the App would approve unreviewed code")
    if cfg.review_enabled and cfg.review_provider not in ("other", *cfg.providers):
        raise ValueError(f"{path}: {name}: review.provider `{cfg.review_provider}` is not configured")
    return cfg
