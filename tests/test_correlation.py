from unbroken.replay import Correlator


def response(body=None, headers=None, encoding="json"):
    data = {
        "status": 200,
        "headers": headers or {},
        "encoding": encoding if body is not None else "empty",
    }
    if body is not None:
        data["body"] = body
    return {"at": "2026-12-19T10:00:00+00:00", "response": data}


def test_tokens_flow_into_later_requests():
    c = Correlator()
    c.learn(response({"token": "abc123def456"}), response({"token": "zzz999yyy888"}))
    req = c.apply(
        {"method": "GET", "path": "/me", "headers": {"authorization": "Bearer abc123def456"}}
    )
    assert req["headers"]["authorization"] == "Bearer zzz999yyy888"


def test_ids_from_a_created_record_map_into_paths():
    c = Correlator()
    c.learn(response({"id": 5, "name": "x"}), response({"id": 6, "name": "x"}))
    assert c.apply({"method": "GET", "path": "/items/5"})["path"] == "/items/6"
    assert c.apply({"method": "GET", "path": "/items", "query": "page=5"})["query"] == "page=6"


def test_values_inside_lists_are_not_learned():
    c = Correlator()
    c.learn(
        response({"items": [{"id": 2}, {"id": 1}]}), response({"items": [{"id": 1}, {"id": 2}]})
    )
    assert c.apply({"method": "DELETE", "path": "/items/1"})["path"] == "/items/1"


def test_plain_words_and_counts_are_not_learned():
    c = Correlator()
    c.learn(
        response({"status": "active", "count": 3}), response({"status": "inactive", "count": 4})
    )
    req = {"method": "GET", "path": "/items/3", "query": "status=active"}
    assert c.apply(req) == req


def test_cookies_are_carried():
    c = Correlator()
    c.learn(
        response({}, headers={"set-cookie": "session=old-value-1; Path=/; HttpOnly"}),
        response({}, headers={"set-cookie": "session=new-value-2; Path=/; HttpOnly"}),
    )
    req = c.apply(
        {"method": "GET", "path": "/", "headers": {"cookie": "theme=dark; session=old-value-1"}}
    )
    assert req["headers"]["cookie"] == "theme=dark; session=new-value-2"


def test_json_request_bodies_are_updated():
    c = Correlator()
    c.learn(response({"cart_id": "cart_91f2a7c4"}), response({"cart_id": "cart_0b8e11aa"}))
    req = c.apply(
        {"method": "POST", "path": "/pay", "encoding": "json", "body": {"cart": "cart_91f2a7c4"}}
    )
    assert req["body"] == {"cart": "cart_0b8e11aa"}


def test_conflicting_values_are_dropped():
    c = Correlator()
    c.learn(response({"id": 1}), response({"id": 2}))
    c.learn(response({"id": 1}), response({"id": 3}))
    assert c.apply({"method": "GET", "path": "/x/1"})["path"] == "/x/1"
