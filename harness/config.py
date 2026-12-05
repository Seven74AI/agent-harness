"""Configuration: one TOML file, secrets from the environment."""

import os
import tomllib
from dataclasses import dataclass, field


@dataclass
class Config:
    repo: str
    state_dir: str
    poll_seconds: int = 60
    max_concurrent: int = 2
    max_attempts: int = 2
    build_timeout_minutes: int = 180    # launch -> PR opened
    pr_timeout_minutes: int = 720       # PR opened -> merged
    review_timeout_minutes: int = 60    # review launched -> verdict posted
    max_review_rounds: int = 3
    pause_minutes: int = 15             # queue pause after a provider outage
    base_branch: str = "main"

    label_trigger: str = "ready-for-agent"
    label_building: str = "agent-building"
    label_needs_human: str = "needs-human"
    label_local: str = "runner:vps"

    weights: dict = field(default_factory=lambda: {"claude": 100})
    fallback: bool = False

    review_enabled: bool = True
    review_provider: str = "other"      # a provider name, or "other" (not the builder)

    merge_method: str = "squash"
    require_checks: bool = True

    build_instructions: str = ""
    providers: dict = field(default_factory=dict)
    notify_url: str = ""
    notify_on_merge: bool = True

    @property
    def db_path(self):
        return os.path.join(self.state_dir, "harness.db")


def load(path):
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    labels = raw.get("labels", {})
    routing = raw.get("routing", {})
    review = raw.get("review", {})
    merge = raw.get("merge", {})
    notify = raw.get("notify", {})
    top = {k: v for k, v in raw.items() if not isinstance(v, dict)}
    for required in ("repo", "state_dir"):
        if not top.get(required):
            raise ValueError(f"{path}: `{required}` is required")
    cfg = Config(**top)
    for key in ("trigger", "building", "needs_human", "local"):
        if key in labels:
            setattr(cfg, f"label_{key}", labels[key])
    cfg.weights = dict(routing.get("weights", cfg.weights))
    cfg.fallback = routing.get("fallback", cfg.fallback)
    cfg.review_enabled = review.get("enabled", cfg.review_enabled)
    cfg.review_provider = review.get("provider", cfg.review_provider)
    cfg.merge_method = merge.get("method", cfg.merge_method)
    cfg.require_checks = merge.get("require_checks", cfg.require_checks)
    cfg.build_instructions = raw.get("build", {}).get("instructions", "")
    cfg.providers = raw.get("providers", {})
    cfg.notify_url = notify.get("url", "")
    cfg.notify_on_merge = notify.get("on_merge", True)
    for name, weight in cfg.weights.items():
        if weight > 0 and name not in cfg.providers:
            raise ValueError(f"{path}: routing weight for `{name}` but no [providers.{name}]")
    if cfg.review_enabled and cfg.review_provider not in ("other", *cfg.providers):
        raise ValueError(f"{path}: review.provider `{cfg.review_provider}` has no [providers] entry")
    return cfg
