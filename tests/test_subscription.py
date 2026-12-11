from harness.subscription import parse_subscription


LIVE = {
    "five_hour": None,
    "seven_day": {"utilization": 40.0, "utilization_precise": 39.3,
                  "resets_at": "2026-12-12T05:00:00+00:00"},
    "seven_day_opus": None,
    "limits": [
        {"kind": "weekly_all", "percent": 40, "percent_precise": 39.3,
         "resets_at": "2026-12-12T05:00:00+00:00", "is_active": True},
        {"kind": "weekly_scoped", "percent": 16, "percent_precise": 16.0,
         "resets_at": "2026-12-12T05:00:00+00:00",
         "scope": {"model": {"display_name": "Fable"}}},
    ],
    "seven_day_breakdown": {"rows": [
        {"key": "claude_code", "display_name": "Claude Code", "percent": 100, "percent_of_limit": 40},
        {"key": "chat", "display_name": "Chats", "percent": 0, "percent_of_limit": 0},
    ]},
}


def test_limits_are_the_plan_bars_and_the_old_keys_are_not_counted_twice():
    parsed = parse_subscription(LIVE)
    assert [(w["label"], w["percent"]) for w in parsed["windows"]] == [
        ("Weekly", 39.3), ("Weekly Fable", 16.0)]
    assert parsed["windows"][0]["resets_at"].startswith("2026-12-12")
    code, chats = parsed["breakdown"]
    assert code == {"name": "Claude Code", "share": 100, "of_limit": 40}
    assert chats["share"] == 0


def test_legacy_windows_are_used_when_there_is_no_limits_array():
    parsed = parse_subscription({
        "five_hour": {"utilization": 6, "resets_at": "2026-04-08T18:59:59Z"},
        "seven_day": {"utilization": 35, "resets_at": "2026-04-14T16:59:59Z"},
        "seven_day_sonnet": None,
    })
    assert [(w["label"], w["percent"]) for w in parsed["windows"]] == [("Session", 6), ("Weekly", 35)]
    assert parse_subscription({"limits": []})["windows"] == []
    assert parse_subscription("nope")["windows"] == []

