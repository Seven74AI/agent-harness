"""Cost lines: what each provider reports, and what a session log line means."""

from harness.costs import (
    assign_roles,
    cursor_lines,
    external_id_from_url,
    format_usd,
    local_log_cost,
    sessions_in_message,
)


def test_cursor_usage_is_one_line_per_run_in_dollars():
    lines = cursor_lines({
        "totalUsage": {"inputTokens": 12, "outputTokens": 6, "totalTokens": 18},
        "cost": {"rawCostCents": 152.5, "chargedCents": 0},
        "runs": [
            {"id": "run-1", "usage": {"inputTokens": 10, "outputTokens": 4,
                                      "cacheReadTokens": 1, "cacheWriteTokens": 2},
             "cost": {"rawCostCents": 12.5, "chargedCents": 0}},
            {"id": "run-2", "usage": {"inputTokens": 2, "outputTokens": 2,
                                      "cacheReadTokens": 0, "cacheWriteTokens": 0},
             "cost": {"rawCostCents": 140, "chargedCents": 40}},
        ],
    })
    assert [line["part_id"] for line in lines] == ["run-1", "run-2"]
    assert lines[0]["charged_usd"] == 0                  # included in the plan, still a figure
    assert lines[0]["list_usd"] == 0.125
    assert lines[0]["status"] == "known" and lines[0]["basis"] == "cursor"
    assert lines[0]["input_tokens"] == 10 and lines[0]["cache_write_tokens"] == 2
    assert lines[1]["charged_usd"] == 0.4 and lines[1]["list_usd"] == 1.4


def test_cursor_usage_keeps_a_model_when_the_payload_names_one():
    lines = cursor_lines({"runs": [{
        "id": "run-1", "model": {"id": "grok-4.7"},
        "cost": {"chargedCents": 0, "rawCostCents": 10},
    }]})
    assert lines[0]["model"] == "grok-4.7"
    plain = cursor_lines({"runs": [{"id": "run-2", "model": "other",
                                    "cost": {"chargedCents": 1, "rawCostCents": 1}}]})
    assert plain[0]["model"] == "other"


def test_cursor_usage_without_a_cost_stays_pending():
    lines = cursor_lines({"runs": [{"id": "run-1", "usage": {"inputTokens": 3, "outputTokens": 1}}]})
    assert lines[0]["status"] == "pending"
    assert lines[0]["charged_usd"] is None and lines[0]["list_usd"] is None
    assert lines[0]["input_tokens"] == 3


def test_cursor_usage_without_runs_is_one_agent_line():
    lines = cursor_lines({"totalUsage": {"inputTokens": 8, "outputTokens": 1},
                          "cost": {"rawCostCents": 5, "chargedCents": 5}})
    assert len(lines) == 1 and lines[0]["part_id"] == ""
    assert lines[0]["charged_usd"] == 0.05 and lines[0]["input_tokens"] == 8


def test_cursor_runs_are_priced_oldest_first_when_they_have_times():
    lines = cursor_lines({"runs": [
        {"id": "newer", "createdAt": "2026-12-02T00:00:00Z", "cost": {"chargedCents": 2, "rawCostCents": 2}},
        {"id": "older", "createdAt": "2026-12-01T00:00:00Z", "cost": {"chargedCents": 1, "rawCostCents": 1}},
    ]})
    assert [line["part_id"] for line in lines] == ["older", "newer"]


def test_roles_keep_a_recorded_follow_up_and_leave_the_rest_as_the_launch():
    roles = assign_roles("build", {"run-follow": "follow_up"}, ["run-build", "run-follow", "run-later"])
    assert roles == {"run-build": "build", "run-follow": "follow_up", "run-later": "follow_up"}
    assert assign_roles("review", {}, ["run-a", "run-b"]) == {"run-a": "review", "run-b": "review"}


def test_format_usd_keeps_a_fraction_of_a_cent():
    assert format_usd(None) == "—"
    assert format_usd(0) == "$0.00"
    assert format_usd(1.2) == "$1.20"
    assert format_usd(0.00126) == "$0.0013"


def test_session_ids_come_out_of_the_event_the_dispatcher_already_writes():
    review = "review 2 of 8f75e07 started with cursor https://cursor.com/agents/bc-87d510f3-f70b-464d-bec9-435ac3d32e00"
    build = "build started with claude (attempt 1) https://claude.ai/code/cse_01CgLgPTn7ibsuAqt8C26jG9"
    follow = "sent the review findings to the claude agent https://claude.ai/code/cse_01NEW"
    assert sessions_in_message(review) == (
        "review", "cursor", "https://cursor.com/agents/bc-87d510f3-f70b-464d-bec9-435ac3d32e00")
    assert sessions_in_message(build)[0] == "build"
    assert sessions_in_message(follow)[0] == "follow_up"
    assert sessions_in_message("sent the CI failure to the cursor agent") is None
    assert external_id_from_url("cursor", sessions_in_message(review)[2]) == (
        "bc-87d510f3-f70b-464d-bec9-435ac3d32e00")
    assert external_id_from_url("claude", sessions_in_message(build)[2]) == "cse_01CgLgPTn7ibsuAqt8C26jG9"
    assert external_id_from_url("cursor", "https://example.test/cursor") == ""


def test_local_log_uses_the_result_and_breaks_it_down_by_model():
    text = "\n".join([
        '{"type":"assistant","message":{"usage":{"input_tokens":1}}}',
        '{"type":"result","subtype":"success","total_cost_usd":0.5,"model_usage":{'
        '"claude-sonnet":{"inputTokens":100,"outputTokens":20,'
        '"cacheReadInputTokens":5,"cacheCreationInputTokens":7,"costUSD":0.2},'
        '"claude-haiku":{"input_tokens":3,"output_tokens":4,"cost_usd":0.3}}}',
    ])
    cost = local_log_cost(text)
    assert cost["basis"] == "estimate" and cost["status"] == "known"
    assert cost["charged_usd"] is None and cost["list_usd"] == 0.5
    assert cost["input_tokens"] == 103 and cost["output_tokens"] == 24
    assert cost["cache_read_tokens"] == 5 and cost["cache_write_tokens"] == 7
    assert cost["model"] == ""          # more than one model
    assert '"claude-haiku"' in cost["detail"] and '"claude-sonnet"' in cost["detail"]


def test_a_zeroed_crash_result_keeps_the_earlier_total():
    text = "\n".join([
        '{"type":"result","subtype":"success","total_cost_usd":1.25}',
        '{"type":"result","subtype":"error_during_execution","total_cost_usd":0}',
    ])
    assert local_log_cost(text)["list_usd"] == 1.25
    assert local_log_cost('{"type":"result","subtype":"success","total_cost_usd":0}')["list_usd"] == 0
    assert local_log_cost("not a result\n") is None
