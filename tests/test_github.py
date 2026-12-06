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


def test_checks_count_only_the_newest_run_of_each_check(monkeypatch):
    gh = GitHub("o/r")
    app = {"id": 15368}
    runs = [  # the branch went back to a commit whose first CI run had failed
        {"id": 3, "name": "e2e", "app": app, "status": "completed", "conclusion": "success"},
        {"id": 4, "name": "lint", "app": app, "status": "completed", "conclusion": "success"},
        {"id": 1, "name": "e2e", "app": app, "status": "completed", "conclusion": "failure"},
        {"id": 2, "name": "lint", "app": app, "status": "completed", "conclusion": "success"},
    ]
    monkeypatch.setattr(gh, "_paged", lambda path, key=None: runs)
    monkeypatch.setattr(gh, "_api", lambda method, path, body=None: {"statuses": []})
    assert gh.check_details("abc") == ("passed", [])
    runs.append({"id": 5, "name": "e2e", "app": app, "status": "in_progress", "conclusion": None})
    assert gh.checks("abc") == "pending"
