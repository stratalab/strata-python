"""``db.kv`` — the key-value namespace."""

from __future__ import annotations

from typing import Any, Iterator, Optional, Sequence

from .._results import BatchResult, Page, Sample
from ..clock import TimeLike
from .base import PAGE_SIZE, Namespace


def _kv_entries(entries: Any) -> list[dict]:
    """Normalizes a dict / list-of-(k, v) / list-of-dict into wire entries."""
    if isinstance(entries, dict):
        return [{"key": k, "value": v} for k, v in entries.items()]
    out = []
    for entry in entries:
        if isinstance(entry, dict):
            out.append({"key": entry["key"], "value": entry["value"]})
        else:
            key, value = entry
            out.append({"key": key, "value": value})
    return out


class KVNamespace(Namespace):
    """Binary key-value storage. Keys and values accept ``str`` (UTF-8) or ``bytes``.

    Examples:
        >>> _ = db.kv.put("greeting", "hello")
        >>> db.kv.get("greeting")
        b'hello'
        >>> db.kv.exists("greeting")
        True
        >>> _ = db.kv.put_many({"a": "1", "b": "2"})
        >>> db.kv.get_many(["a", "b", "missing"])
        [b'1', b'2', None]
    """

    # --- single-record ---

    def put(self, key: str | bytes, value: str | bytes) -> Any:
        """Stores or replaces a value. Returns a write result (receipt + effect).

        Examples:
            >>> _ = db.kv.put("setting", "v1")
            >>> _ = db.kv.put("setting", "v2")  # replaces the visible value
            >>> db.kv.get("setting")
            b'v2'
        """
        return self._c.kv_put(key, value, **self._scope)

    def get(self, key: str | bytes, *, as_of: Optional[int] = None, as_of_time: Optional[TimeLike] = None) -> Optional[bytes]:
        """Returns the value bytes, or ``None`` if absent.

        Time travel takes either clock, never both (see :mod:`stratadb.clock`):
        ``as_of`` is a commit ``timestamp`` — a position on the logical commit
        timeline, never a date; ``as_of_time`` is a wall-clock instant (a
        ``datetime``, ``date``, ISO string, or epoch micros). A point outside
        the branch's history raises
        :class:`~stratadb.errors.HistoryUnavailableError` rather than clamping,
        and the code names the end it missed (engine 1.2.8):
        ``…before_first_commit`` or ``…after_latest_commit`` — which is where
        ``datetime.now()`` lands, so omit both to read the latest.

        Examples:
            >>> _ = db.kv.put("greeting", "hello")
            >>> db.kv.get("greeting")
            b'hello'
            >>> db.kv.get("absent") is None
            True
        """
        result = self._c.kv_get(key, **self._temporal(as_of, as_of_time), **self._scope)
        return result.value.value if result.found else None

    def get_entry(self, key: str | bytes, *, as_of: Optional[int] = None, as_of_time: Optional[TimeLike] = None) -> Any:
        """Returns the value with its commit metadata (version, timestamp), or ``None``."""
        result = self._c.kv_get(key, **self._temporal(as_of, as_of_time), **self._scope)
        return result.value if result.found else None

    def delete(self, key: str | bytes) -> Any:
        """Deletes a key. Returns a write result.

        Examples:
            >>> _ = db.kv.put("temp", "scratch")
            >>> _ = db.kv.delete("temp")
            >>> db.kv.exists("temp")
            False
        """
        return self._c.kv_delete(key, **self._scope)

    def exists(self, key: str | bytes) -> bool:
        """Whether the key currently has a visible value.

        Examples:
            >>> _ = db.kv.put("k", "v")
            >>> db.kv.exists("k")
            True
            >>> db.kv.exists("absent")
            False
        """
        return self._c.kv_exists(key, **self._scope)

    def history(self, key: str | bytes) -> Optional[list]:
        """Full version history (tombstones included), or ``None`` if the key never existed.

        Each row carries ``committed_at`` — the UTC epoch microseconds the
        commit was applied, or ``None`` for one written before engine 1.2.1 or
        replayed from an import. Format it with
        :func:`stratadb.to_datetime`; ``timestamp`` beside it is the commit
        timeline's counter, not a date.

        Examples:
            >>> db.kv.history("absent") is None
            True
        """
        result = self._c.kv_history(key, **self._scope)
        return result.items if result is not None else None

    def count(self, prefix: Optional[str | bytes] = None, *, as_of: Optional[int] = None, as_of_time: Optional[TimeLike] = None) -> int:
        """Number of visible keys, optionally under a prefix.

        Examples:
            >>> _ = db.kv.put("a", "1")
            >>> _ = db.kv.put("b", "2")
            >>> db.kv.count()
            2
        """
        return self._c.kv_count(prefix=prefix, **self._temporal(as_of, as_of_time), **self._scope)

    # --- listing / pagination ---

    def keys(
        self,
        prefix: Optional[str | bytes] = None,
        *,
        limit: Optional[int] = None,
        cursor: Optional[Any] = None,
        as_of: Optional[int] = None,
        as_of_time: Optional[TimeLike] = None,
    ) -> Page:
        """One page of keys under ``prefix`` (``bytes`` each).

        Examples:
            >>> _ = db.kv.put("user:1", "a")
            >>> _ = db.kv.put("user:2", "b")
            >>> _ = db.kv.put("other", "c")
            >>> db.kv.keys("user:").items
            [b'user:1', b'user:2']
        """
        return self._listing(
            lambda cur, lim: self._c.kv_list(
                prefix=prefix, limit=lim, cursor=cur, **self._temporal(as_of, as_of_time), **self._scope
            ),
            limit=limit,
            start=cursor,
        )

    def iter_keys(
        self,
        prefix: Optional[str | bytes] = None,
        *,
        as_of: Optional[int] = None,
        as_of_time: Optional[TimeLike] = None,
    ) -> Iterator[bytes]:
        """Iterates every key under ``prefix``, paginating internally."""
        cursor = None
        while True:
            page = self._c.kv_list(
                prefix=prefix, limit=PAGE_SIZE, cursor=cursor, **self._temporal(as_of, as_of_time), **self._scope
            )
            yield from page.items
            if not page.has_more:
                return
            cursor = page.cursor

    def scan(
        self,
        start: Optional[str | bytes] = None,
        *,
        limit: Optional[int] = None,
        cursor: Optional[Any] = None,
    ) -> Page:
        """One page of full rows (key + value + version) from ``start``/``cursor``.

        Examples:
            >>> _ = db.kv.put("a", "1")
            >>> _ = db.kv.put("b", "2")
            >>> [row.key for row in db.kv.scan()]
            [b'a', b'b']
        """
        begin = cursor if cursor is not None else start
        return self._listing(
            lambda cur, lim: self._c.kv_scan(start=cur, limit=lim, **self._scope),
            limit=limit,
            start=begin,
        )

    def iter_rows(self, start: Optional[str | bytes] = None) -> Iterator[Any]:
        """Iterates every row from ``start``, paginating internally."""
        begin = start
        while True:
            page = self._c.kv_scan(start=begin, limit=PAGE_SIZE, **self._scope)
            yield from page.items
            if not page.has_more:
                return
            begin = page.cursor

    def sample(self, prefix: Optional[str | bytes] = None, *, count: Optional[int] = None) -> Sample:
        """A deterministic representative sample plus the total count.

        Examples:
            >>> _ = db.kv.put("a", "1")
            >>> _ = db.kv.put("b", "2")
            >>> _ = db.kv.put("c", "3")
            >>> db.kv.sample().total_count
            3
        """
        return Sample.from_wire(self._c.kv_sample(prefix=prefix, count=count, **self._scope))

    # --- batch ---

    def put_many(self, entries: Any) -> BatchResult:
        """Writes many entries in one commit. Accepts a dict or a list of (key, value).

        Examples:
            >>> _ = db.kv.put_many([{"key": "a", "value": "1"}, {"key": "b", "value": "2"}])
            >>> db.kv.get_many(["a", "b"])
            [b'1', b'2']
        """
        return BatchResult.from_wire(self._c.kv_batch_put(_kv_entries(entries), **self._scope))

    def get_many(
        self,
        keys: Sequence[str | bytes],
        *,
        as_of: Optional[int] = None,
        as_of_time: Optional[TimeLike] = None,
    ) -> list[Optional[bytes]]:
        """Reads many keys; returns value bytes or ``None`` per key, in order.

        Every key is read from one snapshot, so a batch cannot straddle a
        concurrent write. Takes either clock (engine 1.2.8), on the same terms
        as :meth:`get`: with ``as_of`` or ``as_of_time`` every key is read as
        of that one position, and a key that did not exist yet is ``None`` in
        place.

        Examples:
            >>> _ = db.kv.put_many([{"key": "a", "value": "1"}, {"key": "b", "value": "2"}])
            >>> db.kv.get_many(["a", "b", "missing"])
            [b'1', b'2', None]
        """
        result = self._c.kv_batch_get(
            list(keys), **self._temporal(as_of, as_of_time), **self._scope
        )
        out: list[Optional[bytes]] = [None] * len(result.items)
        for item in result.items:
            out[item.index] = (
                item.result.value if item.result is not None and item.result.found else None
            )
        return out

    def delete_many(self, keys: Sequence[str | bytes]) -> BatchResult:
        """Deletes many keys in one commit.

        Examples:
            >>> _ = db.kv.put_many([{"key": "a", "value": "1"}, {"key": "b", "value": "2"}])
            >>> _ = db.kv.delete_many(["a", "b"])
            >>> db.kv.exists_many(["a", "b"])
            [False, False]
        """
        return BatchResult.from_wire(self._c.kv_batch_delete(list(keys), **self._scope))

    def exists_many(self, keys: Sequence[str | bytes]) -> list[bool]:
        """Presence of many keys, in order.

        Examples:
            >>> _ = db.kv.put_many([{"key": "a", "value": "1"}])
            >>> db.kv.exists_many(["a", "missing"])
            [True, False]
        """
        result = self._c.kv_batch_exists(list(keys), **self._scope)
        out: list[bool] = [False] * len(result.items)
        for item in result.items:
            out[item.index] = bool(item.result.exists) if item.result is not None else False
        return out
