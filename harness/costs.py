"""What a session cost, from the figures each provider actually returns.

Cursor bills in cents on the usage API. A local Claude run writes an estimate
into its stream-json log. A Claude cloud routine returns a session and no
dollar amount; those lines stay unreported.
"""

import json
import os
import re


CLAUDE_UNREPORTED = (
    "The Claude Code routine API returns the session but not its cost. "
    "This session draws subscription usage.")

_CURSOR_AGENT = re.compile(r"/agents/(bc-[0-9a-fA-F-]{8,})")
_CLAUDE_SESSION = re.compile(r"/(cse_[A-Za-z0-9]+)")
_RUN_LOG = re.compile(r"run-\d+\.log")

SESSION_LINES = (
    ("build", re.compile(r"^build started with ([A-Za-z0-9_]+) .*?(https://\S+)\s*$")),
    ("review", re.compile(r"^review \d+ of \S+ started with ([A-Za-z0-9_]+) (https://\S+)\s*$")),
    ("retrospective", re.compile(
        r"^retrospective started with ([A-Za-z0-9_]+) (https://\S+)\s*$")),
    ("follow_up", re.compile(
        r"^sent the \S+(?: \S+)? to the ([A-Za-z0-9_]+) agent (https://\S+)\s*$")),
)

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
              "reasoning_tokens")


def format_usd(amount):
    """A dollar figure. Amounts under a cent keep four places so they stay visible."""
    if amount is None:
        return "—"
    sign = "-" if amount < 0 else ""
    magnitude = abs(amount)
    digits = 4 if 0 < magnitude < 0.01 else 2
    return f"{sign}${magnitude:.{digits}f}"


def sessions_in_message(message):
    """(role, provider, url) from a dispatcher event, or None."""
    if not isinstance(message, str):
        return None
    for role, pattern in SESSION_LINES:
        found = pattern.search(message)
        if found:
            return role, found.group(1), found.group(2)
    return None


def external_id_from_url(provider, url):
    """The session or agent id in a provider URL, or '' when the URL has none."""
    if provider == "cursor":
        found = _CURSOR_AGENT.search(url or "")
    elif provider == "claude":
        found = _CLAUDE_SESSION.search(url or "")
    else:
        return ""
    return found.group(1) if found else ""


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or abs(value) == float("inf"):
        return None
    return value


def _pick(data, *keys):
    if not isinstance(data, dict):
        return None
    for key in keys:
        number = _number(data.get(key))
        if number is not None:
            return number
    return None


def _tokens(usage):
    if not isinstance(usage, dict):
        return {}
    out = {}
    mapping = {
        "input_tokens": ("inputTokens", "input_tokens"),
        "output_tokens": ("outputTokens", "output_tokens"),
        "cache_read_tokens": ("cacheReadTokens", "cacheReadInputTokens", "cache_read_input_tokens"),
        "cache_write_tokens": ("cacheWriteTokens", "cacheCreationInputTokens",
                               "cache_creation_input_tokens"),
        "reasoning_tokens": ("reasoningTokens", "reasoning_tokens"),
    }
    for name, keys in mapping.items():
        number = _pick(usage, *keys)
        if number is not None:
            out[name] = int(number)
    return out


def _model_name(value):
    """A model id from a string or `{id}` object, or '' when the payload has none."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name = value.get("id") or value.get("name") or ""
        return name if isinstance(name, str) else ""
    return ""


def _cents_to_usd(cost):
    """(charged, list) in dollars. None where the usage payload has no figure."""
    charged = _pick(cost, "chargedCents")
    raw = _pick(cost, "rawCostCents")
    return (None if charged is None else charged / 100,
            None if raw is None else raw / 100)


def cursor_lines(payload):
    """One cost line per Cursor run. Totals are used only when there is no run list.

    Runs that carry `createdAt` are oldest first, so the launch precedes follow-ups.
    A missing `cost` object leaves the line pending: tokens are not a dollar amount.
    """
    if not isinstance(payload, dict):
        return []
    runs = [run for run in (payload.get("runs") or []) if isinstance(run, dict)]
    if any(run.get("createdAt") for run in runs):
        runs.sort(key=lambda run: run.get("createdAt") or "")
    if not runs:
        charged, listed = _cents_to_usd(payload.get("cost"))
        tokens = _tokens(payload.get("totalUsage"))
        if charged is None and listed is None and not tokens:
            return []
        return [_line("", charged, listed, tokens, _model_name(payload.get("model")))]
    return [_line(str(run.get("id") or run.get("runId") or ""),
                  *_cents_to_usd(run.get("cost")), _tokens(run.get("usage")),
                  _model_name(run.get("model")))
            for run in runs]


def _line(part_id, charged, listed, tokens, model=""):
    return {"part_id": part_id, "basis": "cursor", "model": model,
            "status": "known" if charged is not None or listed is not None else "pending",
            "charged_usd": charged, "list_usd": listed, **tokens}


def assign_roles(parent_role, known, part_ids):
    """Role for each run. A part already recorded keeps its role.

    On a build, the first run that is not already a follow-up is the build and
    later new runs are follow-ups. A review's runs all stay reviews.
    """
    roles = dict(known)
    assigned_build = any(role == "build" for role in roles.values())
    out = {}
    for part in part_ids:
        if part in roles:
            role = roles[part]
        elif parent_role != "build":
            role = parent_role
        elif not assigned_build:
            role = "build"
            assigned_build = True
        else:
            role = "follow_up"
        roles[part] = role
        out[part] = role
    return out


def _model_entry(name, usage):
    tokens = _tokens(usage)
    cost = _pick(usage, "costUSD", "cost_usd")
    return {"model": name, "list_usd": cost, **tokens}


def local_log_cost(text):
    """The estimate from a `claude -p --output-format stream-json` log, or None.

    The last result is the session total. A crash can emit a following result
    with the totals zeroed; the earlier result is kept in that case.
    `charged_usd` stays empty: this number is Claude Code's estimate, not a bill.
    """
    results = []
    for line in (text or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            results.append(event)
    if not results:
        return None
    chosen = results[-1]
    cost = _number(chosen.get("total_cost_usd"))
    crashed = chosen.get("subtype") == "error_during_execution" and not cost
    if crashed and len(results) > 1:
        earlier = _number(results[-2].get("total_cost_usd"))
        if earlier:
            chosen, cost = results[-2], earlier
    models = chosen.get("model_usage") or chosen.get("modelUsage") or {}
    if not isinstance(models, dict):
        models = {}
    entries = [_model_entry(name, usage) for name, usage in models.items() if isinstance(usage, dict)]
    totals = {key: 0 for key in TOKEN_KEYS}
    saw_token = False
    for entry in entries:
        for key in TOKEN_KEYS:
            if key in entry:
                totals[key] += entry[key]
                saw_token = True
    line = {"basis": "estimate", "status": "known" if cost is not None else "pending",
            "charged_usd": None, "list_usd": cost,
            "model": entries[0]["model"] if len(entries) == 1 else "",
            "detail": json.dumps(entries, ensure_ascii=False) if entries else "",
            "note": ""}
    if saw_token:
        line.update(totals)
    return line


def read_run_log(url, workdir, limit=512 * 1024):
    """The tail of a local run log, or '' when `url` is not that log.

    Only `run-<n>.log` directly inside the configured workdir is read.
    """
    if not workdir or not url or not _RUN_LOG.fullmatch(os.path.basename(url)):
        return ""
    root = os.path.realpath(workdir)
    path = os.path.realpath(url)
    if os.path.dirname(path) != root:
        return ""
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - limit))
            data = handle.read()
    except OSError:
        return ""
    if size > limit:
        data = data.split(b"\n", 1)[-1]
    return data.decode("utf-8", errors="replace")
