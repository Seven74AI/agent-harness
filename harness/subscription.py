"""Claude plan usage: the session and weekly bars, not a per-session price.

The figure comes from the same endpoint Claude Code's /usage command reads
(`GET /api/oauth/usage`) with the sign-in already on this machine. It is a
percent of the plan, shared by every Claude session on the account.
"""

import json
import os
import urllib.error
import urllib.request


USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

_LEGACY = (
    ("five_hour", "Session"),
    ("seven_day", "Weekly"),
    ("seven_day_opus", "Weekly Opus"),
    ("seven_day_sonnet", "Weekly Sonnet"),
)


def parse_subscription(payload):
    """Windows and the weekly breakdown. `limits` wins over the older top-level keys."""
    if not isinstance(payload, dict):
        return {"windows": [], "breakdown": [], "error": ""}
    windows = _from_limits(payload.get("limits"))
    if not windows:
        windows = _from_legacy(payload)
    return {"windows": windows, "breakdown": _breakdown(payload), "error": ""}


def _percent(item, *keys):
    for key in keys:
        value = item.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value != value or abs(value) == float("inf"):
            continue
        return float(value)
    return None


def _from_limits(limits):
    if not isinstance(limits, list):
        return []
    windows = []
    for item in limits:
        if not isinstance(item, dict):
            continue
        percent = _percent(item, "percent_precise", "percent")
        if percent is None:
            continue
        kind = item.get("kind") or ""
        label = {"session": "Session", "weekly_all": "Weekly"}.get(kind)
        if kind == "weekly_scoped":
            model = ((item.get("scope") or {}).get("model") or {}).get("display_name")
            label = f"Weekly {model}" if isinstance(model, str) and model else "Weekly model"
        if not label:
            continue
        windows.append({"label": label, "percent": percent, "resets_at": item.get("resets_at") or ""})
    return windows


def _from_legacy(payload):
    windows = []
    for key, label in _LEGACY:
        item = payload.get(key)
        if not isinstance(item, dict):
            continue
        percent = _percent(item, "utilization_precise", "utilization")
        if percent is None:
            continue
        windows.append({"label": label, "percent": percent, "resets_at": item.get("resets_at") or ""})
    return windows


def _breakdown(payload):
    block = payload.get("seven_day_breakdown")
    rows = block.get("rows") if isinstance(block, dict) else None
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("display_name") or row.get("key")
        if not isinstance(name, str) or not name:
            continue
        out.append({"name": name, "share": _percent(row, "percent"),
                    "of_limit": _percent(row, "percent_of_limit")})
    return out


def signed_in_token(path=None):
    """The access token of the Claude sign-in on this machine, or "" when there is none.

    It is read, never refreshed: `claude` renews it when it runs, and renewing it here
    would sign that CLI out.
    """
    path = path or os.path.expanduser("~/.claude/.credentials.json")
    try:
        with open(path) as handle:
            token = (json.load(handle).get("claudeAiOauth") or {}).get("accessToken")
    except (OSError, ValueError, AttributeError):
        return ""
    return token if isinstance(token, str) else ""


def read_subscription(path=None):
    """The plan bars, or an error that never includes the sign-in token.

    `keep` means a transient failure: the previous bars are still the ones to show.
    """
    token = signed_in_token(path)
    if not token:
        return {"windows": [], "breakdown": [], "error": "Claude is not signed in on this machine"}
    request = urllib.request.Request(
        USAGE_URL, method="GET",
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        if error.code == 429:
            return {"error": "The usage endpoint is rate limited.", "keep": True}
        if error.code == 401:
            return {"windows": [], "breakdown": [],
                    "error": "Claude sign-in expired. Run claude once on this machine."}
        return {"error": f"HTTP {error.code}", "keep": True}
    except (urllib.error.URLError, TimeoutError, ValueError):
        return {"error": "Could not read plan usage.", "keep": True}
    return parse_subscription(payload)
