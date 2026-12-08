"""Тесты клиента просмотров OLX."""
import re

from analytics import db, pageviews


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return self.responses.pop(0)


def _payload_for(query: str, values: dict[str, int]) -> dict:
    data = {}
    ids = re.findall(r'adId: "(\d+)"', query)
    for index, ad_id in enumerate(ids):
        data[f"a{index}"] = {"pageViews": {"pageViews": values[ad_id]}}
    return {"data": data}


def test_fetch_parses_aliases_and_batches(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    values = {"111": 10, "222": 20, "333": 30}
    first = FakeResponse(payload=_payload_for(pageviews._query(["111", "222"]), values))
    second = FakeResponse(payload=_payload_for(pageviews._query(["333"]), values))
    session = FakeSession([first, second])

    result = pageviews.fetch(
        ["111", "222", "333"], session=session, db_path=path,
        batch_size=2, rate_per_min=6000, burst=10,
    )

    assert result.views == values
    assert result.errors == []
    assert len(session.calls) == 2
    assert session.calls[0]["headers"]["Authorization"] == "ANONYMOUS"
    assert session.calls[0]["headers"]["site"] == "olxkz"


def test_fetch_deduplicates_and_rejects_bad_ids(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    response = FakeResponse(payload=_payload_for(pageviews._query(["111"]), {"111": 5}))
    session = FakeSession([response])

    result = pageviews.fetch(
        ["111", "111", "abc", "../x"], session=session, db_path=path,
        rate_per_min=6000, burst=10,
    )

    assert result.views == {"111": 5}
    assert any("некорректный ad_id" in error for error in result.errors)
    assert len(session.calls) == 1


def test_fetch_handles_graphql_errors(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    payload = _payload_for(pageviews._query(["111"]), {"111": 5})
    payload["errors"] = [{"message": "SiteCode header is missing"}]
    session = FakeSession([FakeResponse(payload=payload)])

    result = pageviews.fetch(["111"], session=session, db_path=path, rate_per_min=6000, burst=10)

    assert result.views == {"111": 5}
    assert result.errors == ["SiteCode header is missing"]


def test_fetch_429_penalizes_budget(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    session = FakeSession([FakeResponse(status_code=429, payload={"errors": []})])

    result = pageviews.fetch(["111"], session=session, db_path=path, rate_per_min=6000, burst=10)

    assert result.errors == ["HTTP 429"]
    with db.connect(path) as connection:
        state = connection.execute(
            "SELECT paused_until FROM rate_budget WHERE name = 'olx'"
        ).fetchone()
    assert state["paused_until"] > 0
