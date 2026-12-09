"""P3 behavior tests for the curated db.kv and db.json namespaces.

Assertions are on values, types, codes, and classes — never on message text.
Every test runs on an in-memory database.
"""

from __future__ import annotations

import pytest

import stratadb
from stratadb import errors


@pytest.fixture()
def db():
    database = stratadb.open(cache=True)
    yield database
    database.close()


# --- kv -------------------------------------------------------------------


def test_kv_put_get_roundtrip_str_and_bytes(db):
    db.kv.put("greeting", "hello")
    assert db.kv.get("greeting") == b"hello"
    db.kv.put(b"binkey", b"\x00\x01\x02")
    assert db.kv.get(b"binkey") == b"\x00\x01\x02"


def test_kv_miss_is_none(db):
    assert db.kv.get("absent") is None
    assert db.kv.get_entry("absent") is None


def test_kv_get_entry_carries_version(db):
    db.kv.put("k", "v")
    entry = db.kv.get_entry("k")
    assert entry.value == b"v"
    assert entry.version > 0 and entry.timestamp > 0


def test_kv_exists_and_count(db):
    db.kv.put("a", "1")
    db.kv.put("b", "2")
    assert db.kv.exists("a") is True
    assert db.kv.exists("nope") is False
    assert db.kv.count() == 2


def test_kv_pagination_iterates_all(db):
    for i in range(20):
        db.kv.put(f"k{i:02d}", str(i))
    assert sorted(db.kv.iter_keys()) == sorted(k.encode() for k in (f"k{i:02d}" for i in range(20)))
    rows = list(db.kv.iter_rows())
    assert len(rows) == 20


def test_kv_keys_page_shape(db):
    db.kv.put("a", "1")
    page = db.kv.keys()
    assert list(page) == [b"a"]
    assert page.has_more is False


def test_kv_sample_reports_total(db):
    for i in range(5):
        db.kv.put(f"k{i}", str(i))
    sample = db.kv.sample()
    assert sample.total_count == 5
    assert len(sample) >= 1


def test_kv_batch_ops(db):
    ack = db.kv.put_many({"x": "1", "y": "2"})
    assert ack.status == "ok"
    assert len(ack) == 2
    assert db.kv.get_many(["x", "absent", "y"]) == [b"1", None, b"2"]
    assert db.kv.exists_many(["x", "absent"]) == [True, False]
    assert db.kv.delete_many(["x"]).status == "ok"
    assert db.kv.get("x") is None


def test_kv_batch_reads_can_be_pinned_to_a_version(db):
    # strata-core #3581 (engine 1.2.8): the kv batch read takes either clock, on
    # the same terms as kv.get, and reads every key as of that one position.
    first = db.kv.put_many({"a": "1", "b": "1"})
    db.kv.put("a", "2")
    db.kv.put("later", "3")

    assert db.kv.get_many(["a", "b", "later"]) == [b"2", b"1", b"3"]
    # A key written after the pin is absent *in place*, never skipped, so the
    # answer stays positional.
    pinned = db.kv.get_many(["a", "later", "b"], as_of=first.commit.timestamp)
    assert pinned == [b"1", None, b"1"]

    at_time = db.kv.get_many(["a", "later", "b"], as_of_time=first.commit.committed_at)
    assert at_time == [b"1", None, b"1"]
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.kv.get_many(["a"], as_of=first.commit.timestamp, as_of_time=first.commit.committed_at)
    assert excinfo.value.code == "invalid_argument.executor.as_of_conflict"


def test_kv_batch_read_outside_history_is_refused_not_clamped(db):
    last = db.kv.put("k", "v")
    beyond = last.commit.timestamp + 1_000
    with pytest.raises(errors.HistoryUnavailableError) as excinfo:
        db.kv.get_many(["k"], as_of=beyond)
    assert excinfo.value.code == "history_unavailable.engine.after_latest_commit"
    # strata-core #3763: a pinned batch that reads no key still checks its
    # position, so an empty batch cannot report success at a point that is not
    # in the branch's history.
    with pytest.raises(errors.HistoryUnavailableError) as excinfo:
        db.kv.get_many([], as_of=beyond)
    assert excinfo.value.code == "history_unavailable.engine.after_latest_commit"
    assert db.kv.get_many([]) == []


def test_kv_batch_read_rejects_a_datetime_as_as_of(db):
    # The batch read goes through the same clock guard as every other read:
    # a datetime handed to as_of names the argument the caller wanted.
    from datetime import datetime, timezone

    db.kv.put("k", "v")
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.kv.get_many(["k"], as_of=datetime.now(timezone.utc))
    assert excinfo.value.code == "invalid_argument.sdk.as_of_kind"


def test_kv_history_and_miss(db):
    db.kv.put("k", "1")
    db.kv.put("k", "2")
    history = db.kv.history("k")
    assert len(history) == 2
    assert db.kv.history("never") is None


def test_kv_time_travel(db):
    first = db.kv.put("k", "v1")
    at = first.commit.timestamp
    db.kv.put("k", "v2")
    assert db.kv.get("k") == b"v2"
    assert db.kv.get("k", as_of=at) == b"v1"


# --- json -----------------------------------------------------------------


def test_json_set_get_and_path(db):
    db.json.set("doc", "$", {"name": "note", "n": 5})
    assert db.json.get("doc") == {"name": "note", "n": 5}
    assert db.json.get("doc", "$.name") == "note"


def test_json_set_takes_a_path_or_defaults_it(db):
    # #86: json.get defaulted the path and json.set did not, so the write that
    # mirrors kv.put(key, value) — the natural first one — was a TypeError that
    # named the wrong argument. Both forms work, and both spellings of each.
    db.json.set("whole", {"name": "Ada"})                 # (key, value)
    assert db.json.get("whole") == {"name": "Ada"}

    db.json.set("whole", "$.name", "Grace")               # (key, path, value)
    assert db.json.get("whole", "$.name") == "Grace"

    db.json.set("kw", value={"k": 1})                     # value=
    db.json.set("kw", path="$.k", value=2)                # path= + value=
    assert db.json.get("kw") == {"k": 2}

    # A stored JSON null is a value, not an omitted argument.
    db.json.set("null-doc", None)
    entry = db.json.get_entry("null-doc")
    assert entry is not None and entry.value is None

    # A string is a document, not a path.
    db.json.set("str-doc", "$.not-a-path")
    assert db.json.get("str-doc") == "$.not-a-path"


def test_json_set_without_a_value_is_typed(db):
    # Previously `TypeError: missing 1 required positional argument: 'value'`,
    # which named the argument the caller did supply.
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.json.set("lonely")
    assert excinfo.value.code == "invalid_argument.sdk.command"
    assert "set(key, value)" in excinfo.value.hint


def test_json_miss_is_none(db):
    assert db.json.get("absent") is None
    assert db.json.get_entry("absent") is None


def test_json_exists_count_keys(db):
    db.json.set("a", "$", {"x": 1})
    db.json.set("b", "$", {"y": 2})
    assert db.json.exists("a") is True
    assert db.json.count() == 2
    assert sorted(db.json.keys()) == ["a", "b"]


def test_json_batch_reads_can_be_pinned_to_a_version(db):
    # strata-core #3485: a batch read used to resolve each entry at head, so a
    # write landing mid-batch could be seen by some entries and not others.
    first = db.json.set_many({"a": {"v": 1}, "b": {"v": 1}})
    db.json.set("a", {"v": 2})

    assert db.json.get_many(["a", "b"]) == [{"v": 2}, {"v": 1}]
    pinned = db.json.get_many(["a", "b"], as_of=first.commit.timestamp)
    assert pinned == [{"v": 1}, {"v": 1}]

    at_time = db.json.get_many(["a", "b"], as_of_time=first.commit.committed_at)
    assert at_time == [{"v": 1}, {"v": 1}]
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.json.get_many(["a"], as_of=first.commit.timestamp, as_of_time=first.commit.committed_at)
    assert excinfo.value.code == "invalid_argument.executor.as_of_conflict"


def test_json_batch_ops(db):
    db.json.set_many({"m1": {"a": 1}, "m2": {"b": 2}})
    assert db.json.get_many(["m1", "absent", "m2"]) == [{"a": 1}, None, {"b": 2}]
    assert db.json.delete_many(["m1"]).status in {"ok", "partial"}
    assert db.json.get("m1") is None


def test_json_indexes(db):
    db.json.create_index("byname", "$.name", index_type="tag")
    names = [idx.name for idx in db.json.list_indexes()]
    assert "byname" in names
    db.json.drop_index("byname")
    assert "byname" not in [idx.name for idx in db.json.list_indexes()]


def test_json_time_travel(db):
    first = db.json.set("d", "$", {"v": 1})
    at = first.commit.timestamp
    db.json.set("d", "$", {"v": 2})
    assert db.json.get("d") == {"v": 2}
    assert db.json.get("d", as_of=at) == {"v": 1}


def test_json_history_and_miss(db):
    # Regression for #20: history() on an existing document must not raise
    # (json_history returns a bare list, unlike kv/vectors' page-wrapped result).
    db.json.set("d", "$", {"n": 1})
    db.json.set("d", "$", {"n": 2})
    history = db.json.history("d")
    assert len(history) == 2
    assert [item.value for item in history] == [{"n": 2}, {"n": 1}]  # newest first
    assert db.json.history("never") is None


def test_state_namespace_still_reserved(db):
    with pytest.raises(errors.UnsupportedError):
        _ = db.state
