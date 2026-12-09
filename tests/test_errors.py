"""Error-contract tests (WS2: #51, #52).

Every failure the SDK surfaces must be a ``stratadb.errors.StrataError`` subclass
with a stable ``.code`` — never a bare ``ValueError``/``TypeError``/``KeyError``
that ``except StrataError`` would miss. Assertions match on ``.code``/class,
never on message text.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import stratadb
from stratadb import errors

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def db():
    database = stratadb.open(cache=True)
    yield database
    database.close()


# --- #51: open() surfaces typed errors, not raw StrataNativeError ----------


def test_open_regular_file_raises_typed_error(tmp_path):
    regular_file = tmp_path / "not-a-db"
    regular_file.write_text("i am a file, not a database")
    with pytest.raises(errors.StrataError) as excinfo:
        stratadb.open(str(regular_file))
    exc = excinfo.value
    assert isinstance(exc, errors.StrataError)  # not a raw _stratadb.StrataNativeError
    assert exc.code  # populated, matchable code
    assert not isinstance(exc, ValueError)


def test_double_open_off_mode_raises_typed_error(tmp_path):
    # With ipc="off" a durable open is exclusive: a second off-mode open of the
    # same path raises typed (no brokering). (The default ipc="host" instead
    # brokers in — see tests/test_ipc.py.) Engine 1.2.3 names the condition:
    # another opener holds the writer lock, which is a precondition to fix and
    # not the transient `unavailable` outage it used to report.
    path = str(tmp_path / "db")
    first = stratadb.open(path, ipc="off")  # holds the exclusive process lock
    try:
        with pytest.raises(errors.FailedPreconditionError) as excinfo:
            stratadb.open(path, ipc="off")
        assert excinfo.value.code == "failed_precondition.engine.writer_lock"
    finally:
        first.close()


# --- #52: invalid input raises typed errors, not serde leaks ---------------

# Bucket (a)/(b): serde-rejected args + unserializable payloads → the central
# invalid_argument.sdk.command code.
COMMAND_CASES = [
    ("negative dimension", lambda db: db.vectors.create_collection("x", dimension=-1)),
    ("negative sequence", lambda db: db.events.get(-1)),
    ("negative as_of", lambda db: db.kv.get("k", as_of=-1)),
    ("unknown enum variant", lambda db: db.graphs.analytics.sssp("g", "a", direction="sideways")),
    ("nan in json", lambda db: db.json.set("d", "$", {"x": float("nan")})),
    ("bytes event payload", lambda db: db.events.append("t", b"bytes")),
    ("bogus escape-hatch command", lambda db: db.execute({"type": "not_a_real_command"})),
    # #65: pre-dispatch conversion failures must be typed, not bare TypeError.
    ("none kv key", lambda db: db.kv.put(None, "value")),
    ("dict kv value", lambda db: db.kv.put("key", {"not": "bytes"})),
    ("none query vector", lambda db: db.vectors.query("v", None)),
    ("int upsert vector", lambda db: db.vectors.upsert("v", "k", 7)),
]


@pytest.mark.parametrize("label, call", COMMAND_CASES, ids=[c[0] for c in COMMAND_CASES])
def test_invalid_input_raises_invalid_argument(db, label, call):
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        call(db)
    assert excinfo.value.code == "invalid_argument.sdk.command"


# Bucket (c): batch entries missing a required field → invalid_argument.sdk.entry.
ENTRY_CASES = [
    ("vector entry missing key", lambda db: db.vectors.upsert_many("c", [{"vector": [1.0, 0.0]}])),
    ("json entry missing key", lambda db: db.json.set_many([{"value": 1}])),
    ("event entry missing type", lambda db: db.events.append_many([{"payload": 1}])),
    # #64: graph bulk entries were missed by the batch-entry guard.
    ("graph node wrong field", lambda db: db.graphs.bulk_insert("g", nodes=[{"id": "x"}])),
    ("graph node none", lambda db: db.graphs.bulk_insert("g", nodes=[None])),
    ("graph edge missing dst", lambda db: db.graphs.bulk_insert("g", edges=[{"src": "a"}])),
    ("graph node bad binding", lambda db: db.graphs.bulk_insert("g", nodes=[{"node_id": "a", "binding": {}}])),
]


@pytest.mark.parametrize("label, call", ENTRY_CASES, ids=[c[0] for c in ENTRY_CASES])
def test_batch_entry_missing_field_raises(db, label, call):
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        call(db)
    assert excinfo.value.code == "invalid_argument.sdk.entry"


# Bucket (d): SDK-side argument guard.
def test_fork_version_and_timestamp_is_ambiguous(db):
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.branches.fork("default", "x", version=1, timestamp=1)
    assert excinfo.value.code == "invalid_argument.sdk.fork_ambiguous"


# --- #65: a closed handle raises typed errors, close() stays idempotent ----


def test_closed_handle_raises_typed_error():
    db = stratadb.open(cache=True)
    db.kv.put("k", "v")
    db.close()
    with pytest.raises(errors.FailedPreconditionError) as excinfo:
        db.kv.get("k")
    assert excinfo.value.code == "failed_precondition.sdk.handle_closed"
    with pytest.raises(errors.FailedPreconditionError):
        db.branch  # scope accessors route through the same guard
    db.close()  # idempotent: a second close neither raises nor changes state


def test_malformed_batch_write_op_is_typed(db):
    # graph_batch_write passes ops verbatim to the wire; serde rejects a
    # malformed op and it must surface via the #52 catch, not leak.
    db.graphs.create("bw")
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        db.graphs.batch_write("bw", [{"type": "upsert_node"}])
    assert excinfo.value.code == "invalid_argument.sdk.command"


# --- the class map tracks the engine's error-class enum --------------------


def test_every_registry_class_has_a_typed_subclass():
    # Drift guard for a core re-pin: the bundled registry is the engine's class
    # list, and a class with no entry here degrades to the StrataError base, so
    # `except DataLossError` would never fire. (1.2.0 added data_loss.)
    registry = json.loads((ROOT / "idl" / "v1" / "errors.json").read_text(encoding="utf-8"))
    classes = {entry["class"] for entry in registry["errors"]}
    assert classes - set(errors._ERROR_CLASSES) == set()


def test_out_of_history_codes_stay_in_the_history_unavailable_class():
    # strata-core 1.2.8 split three codes out of `persistence_history`, which
    # now means history that was really pruned. The class did not move, so
    # `except HistoryUnavailableError` keeps catching all four. Read from the
    # registry because `undated_history` needs commits with no recorded instant
    # (pre-1.2.1, or lost to a crash), which a fresh database cannot have.
    registry = json.loads((ROOT / "idl" / "v1" / "errors.json").read_text(encoding="utf-8"))
    by_code = {entry["code"]: entry for entry in registry["errors"]}
    for detail in ("persistence_history", "before_first_commit", "after_latest_commit", "undated_history"):
        entry = by_code[f"history_unavailable.engine.{detail}"]
        exc = errors.error_from_status(
            {
                "class": entry["class"],
                "code": entry["code"],
                "message": entry["message"],
                "retry_policy": entry["retry_policy"],
            }
        )
        assert isinstance(exc, errors.HistoryUnavailableError), detail
        assert exc.code == entry["code"]


def test_format_version_is_a_permanent_precondition():
    # strata-core 1.2.6 added this for the downgrade direction: a database
    # written by a newer Strata than the runtime opening it. Non-retryable —
    # no amount of waiting makes an older binary understand a newer layout.
    exc = errors.error_from_status(
        {
            "class": "failed_precondition",
            "code": "failed_precondition.engine.format_version",
            "message": "The stored layout is incompatible with this runtime.",
            "retry_policy": "never",
            "retryable": False,
        }
    )
    assert isinstance(exc, errors.FailedPreconditionError)
    assert exc.retryable is False and exc.retry_policy == "never"


def test_data_loss_is_its_own_class():
    # strata-core #2749: data_loss.* used to report class "corruption".
    exc = errors.error_from_status(
        {"class": "data_loss", "code": "data_loss.engine.kv_value", "message": "unreadable"}
    )
    assert isinstance(exc, errors.DataLossError)
    assert not isinstance(exc, errors.CorruptionError)
    assert exc.error_class == "data_loss"


# --- regression guards: don't over-catch --------------------------------


def test_valid_command_still_round_trips(db):
    db.kv.put("k", "v")
    assert db.kv.get("k") == b"v"


def test_domain_error_keeps_engine_code(db):
    # A genuine engine error must keep its engine code, not be rewritten to
    # invalid_argument.sdk.command.
    with pytest.raises(errors.NotFoundError) as excinfo:
        db.at(branch="ghost").kv.get("k")
    assert excinfo.value.code == "not_found.engine.branch"


def test_miss_is_not_an_error(db):
    assert db.kv.get("absent") is None


# --- oversized JSON integers rejected at the wire boundary -----------------
# strata-core #2687: the bridge calls guard_json_integers before from_str, so an
# integer outside i64/u64 is rejected instead of being silently coerced to f64.

BIG_INT_CASES = [
    ("json value", lambda db: db.json.set("d", "$", {"n": 2**64})),
    ("event payload", lambda db: db.events.append("e", {"n": 2**100})),
    ("raw execute", lambda db: db.execute({"type": "json_set", "key": "d", "path": "$", "value": {"n": -(2**63) - 1}})),
]


@pytest.mark.parametrize("label, call", BIG_INT_CASES, ids=[c[0] for c in BIG_INT_CASES])
def test_oversized_json_integer_rejected(db, label, call):
    with pytest.raises(errors.InvalidArgumentError) as excinfo:
        call(db)
    assert excinfo.value.code == "invalid_argument.executor.json_number"


def test_in_range_int_and_float_survive(db):
    db.json.set("ok", "$", {"n": 2**63 - 1, "f": 1e20})
    assert db.json.get("ok", "$.n") == 2**63 - 1
    assert db.json.get("ok", "$.f") == 1e20
