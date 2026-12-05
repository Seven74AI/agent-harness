from harness.github import GitHub


def test_find_verdict_filters_by_author(monkeypatch):
    gh = GitHub("o/r")
    posts = {
        "issues/5/comments": [
            {"user": {"login": "Seven74AI"}, "body": "harness-verdict: approve aaaaaaaaaaaaaaaa"},
            {"user": {"login": "cursor[bot]"}, "body": "ok\nharness-verdict: request_changes aaaaaaaaaaaaaaaa"},
        ],
        "pulls/5/reviews": [],
    }
    monkeypatch.setattr(gh, "_paged", lambda path, key=None: posts[path])
    assert gh.find_verdict(5, "aaaaaaaaaaaaaaaa") == "approve"                       # token only
    assert gh.find_verdict(5, "aaaaaaaaaaaaaaaa", ["cursor[bot]"]) == "request_changes"
    assert gh.find_verdict(5, "aaaaaaaaaaaaaaaa", ["someone-else"]) is None
    assert gh.find_verdict(5, "bbbbbbbbbbbbbbbb", ["cursor[bot]"]) is None
