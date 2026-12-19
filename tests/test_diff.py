from unbroken.diff import Comparer, Volatile, compare, line_pattern, noise_patterns


def ex(body=None, status=200, headers=None, db=None, encoding=None, at="2026-12-19T10:00:00+00:00"):
    response = {"status": status, "headers": headers or {}}
    if body is None:
        response["encoding"] = "empty"
    else:
        response["encoding"] = encoding or ("text" if isinstance(body, str) else "json")
        response["body"] = body
    data = {"at": at, "request": {"method": "GET", "path": "/"}, "response": response}
    if db is not None:
        data["db"] = db
    return data


def paths(changes):
    return [(c.path, c.kind) for c in changes]


def test_identical_exchanges_have_no_changes():
    assert compare(ex({"a": 1}), ex({"a": 1})) == []


def test_status_header_and_body_changes():
    changes = compare(
        ex({"a": 1, "b": 2}, status=200, headers={"content-type": "x"}),
        ex({"a": "1", "c": 3}, status=201, headers={"content-type": "y"}),
    )
    assert ("status", "changed") in paths(changes)
    assert ("headers.content-type", "changed") in paths(changes)
    assert ("body.a", "changed") in paths(changes)
    assert ("body.b", "removed") in paths(changes)
    assert ("body.c", "added") in paths(changes)


def test_types_matter():
    assert paths(compare(ex({"n": 1}), ex({"n": 1.0}))) == [("body.n", "changed")]
    assert paths(compare(ex({"n": True}), ex({"n": 1}))) == [("body.n", "changed")]


def test_volatile_paths_and_wildcards():
    volatile = Volatile(["body.items[*].token", "headers.x-request-id"])
    a = ex(
        {"items": [{"token": "a1", "n": 1}, {"token": "b1", "n": 2}]}, headers={"x-request-id": "1"}
    )
    b = ex(
        {"items": [{"token": "a2", "n": 1}, {"token": "b2", "n": 3}]}, headers={"x-request-id": "2"}
    )
    assert paths(Comparer(volatile).compare_exchanges(a, b)) == [("body.items[1].n", "changed")]


def test_volatile_field_still_has_to_exist():
    volatile = Volatile(["body.token"])
    assert paths(Comparer(volatile).compare_exchanges(ex({"token": "a"}), ex({}))) == [
        ("body.token", "removed")
    ]


def test_reorder_of_plain_values():
    assert paths(compare(ex([1, 2, 3]), ex([3, 2, 1]))) == [("body", "reordered")]


def test_reorder_of_records_aligns_by_id():
    a = ex({"rows": [{"id": 2, "v": "x"}, {"id": 1, "v": "y"}]})
    b = ex({"rows": [{"id": 1, "v": "y"}, {"id": 2, "v": "changed"}]})
    assert paths(compare(a, b)) == [("body.rows", "reordered"), ("body.rows[0].v", "changed")]


def test_list_growth_and_shrink():
    assert paths(compare(ex([1, 2]), ex([1, 2, 3]))) == [("body[2]", "added")]
    assert paths(compare(ex([1, 2, 3]), ex([1]))) == [
        ("body[1]", "removed"),
        ("body[2]", "removed"),
    ]


def test_odd_keys_are_quoted():
    assert paths(compare(ex({"a.b": 1}), ex({"a.b": 2}))) == [('body["a.b"]', "changed")]


def test_db_effects_are_compared():
    a = ex({}, db={"orders": {"added": [{"id": 1, "total": 10}]}})
    b = ex({}, db={"orders": {"added": [{"id": 1, "total": 12}]}})
    assert paths(compare(a, b)) == [("db.orders.added[0].total", "changed")]
    assert paths(compare(a, ex({}))) == [("db.orders", "removed")]


def test_times_relative_to_the_request():
    a = ex({"created": "2026-12-19T10:00:01Z"}, at="2026-12-19T10:00:00+00:00")
    b = ex({"created": "2026-12-25T18:30:00Z"}, at="2026-12-25T18:29:59+00:00")
    assert compare(a, b) == []


def test_text_bodies_diff_by_line():
    a = ex("<h1>Hi</h1>\n<p>one</p>\n<p>two</p>")
    b = ex("<h1>Hi</h1>\n<p>one</p>\n<p>three</p>")
    (change,) = compare(a, b)
    assert change.kind == "text"
    assert "- <p>two</p>" in change.lines and "+ <p>three</p>" in change.lines


def test_learned_line_patterns_cover_tokens():
    a = '<input type="hidden" name="csrf_token" value="IjNiZmQ5ZjY3ZGE1.Y8m3cA.k2X9">'
    b = '<input type="hidden" name="csrf_token" value="ImQ4YTc1MGE0ZTFl.Y8m3cQ.p0Lw">'
    pattern = line_pattern(a, b)
    assert pattern is not None
    volatile = Volatile([f"line:{pattern}"])
    page_a = ex(f"<form>\n{a}\n<button>Save</button>\n</form>")
    page_b = ex(f"<form>\n{b}\n<button>Save</button>\n</form>")
    assert Comparer(volatile).compare_exchanges(page_a, page_b) == []
    page_c = ex(f"<form>\n{b}\n<button>Delete</button>\n</form>")
    assert [c.kind for c in Comparer(volatile).compare_exchanges(page_a, page_c)] == ["text"]


def test_noise_patterns_generalise_indices():
    changes = compare(
        ex({"items": [{"t": "a"}, {"t": "b"}]}), ex({"items": [{"t": "c"}, {"t": "d"}]})
    )
    assert noise_patterns(changes) == ["body.items[*].t"]


def test_any_key_wildcard():
    volatile = Volatile(["body.*.etag"])
    a = ex({"x": {"etag": "1", "v": 1}, "y": {"etag": "2"}})
    b = ex({"x": {"etag": "3", "v": 2}, "y": {"etag": "4"}})
    assert paths(Comparer(volatile).compare_exchanges(a, b)) == [("body.x.v", "changed")]


def test_ignoring_a_whole_table():
    volatile = Volatile(["db.audit_log"])
    a = ex({}, db={"audit_log": {"added": [{"id": 1}]}})
    b = ex({}, db={"audit_log": {"added": [{"id": 9}]}})
    assert Comparer(volatile).compare_exchanges(a, b) == []
