"""Append-only, SHA-256 hash-chained JSONL audit log for every risk decision and control event.

Each line carries ``seq``, ``prev_hash`` and ``hash`` (SHA-256 of the canonical
record without ``hash``). Tail truncation also requires a trusted checkpoint.
Lines are flushed and fsynced before returning.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._io import LockTimeout, append_jsonl, canonical_json, file_lock, read_last_line, to_jsonable

GENESIS_HASH = "0" * 64


class AuditLogError(RuntimeError):
    """Raised when the audit log cannot be appended to or is corrupt."""


def _hash_record(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


class RiskAuditLog:
    """Thread-safe append-only audit log; ``path=None`` keeps records in memory."""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._memory: list[dict[str, Any]] = []
        self._seq = 0
        self._last_hash = GENESIS_HASH
        if self.path is not None:
            self._seq, self._last_hash = self._read_tail()

    def _read_tail(self) -> tuple[int, str]:
        if self.path is None:
            raise RuntimeError("in-memory audit log has no tail to read")
        last = read_last_line(self.path)
        if not last:
            return 0, GENESIS_HASH
        try:
            tail = json.loads(last)
            return int(tail["seq"]), str(tail["hash"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AuditLogError(f"audit log tail is corrupt in {self.path}: {exc}") from exc

    @property
    def last_seq(self) -> int:
        if self.path is None:
            return self._seq
        return self._read_tail()[0]

    @property
    def last_hash(self) -> str:
        if self.path is None:
            return self._last_hash
        return self._read_tail()[1]

    def append(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.keys() & {"seq", "ts", "event", "prev_hash", "hash"}:
            raise AuditLogError("audit payload contains a reserved record field")
        with self._lock:
            if self.path is None:
                return self._append_locked(event, payload)
            try:
                with file_lock(f"{self.path}.lock"):
                    self._seq, self._last_hash = self._read_tail()
                    return self._append_locked(event, payload)
            except LockTimeout as exc:
                raise AuditLogError(str(exc)) from exc

    def _append_locked(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        record: dict[str, Any] = {
            "seq": self._seq + 1,
            "ts": self._clock().isoformat(),
            "event": event,
            "prev_hash": self._last_hash,
            **to_jsonable(payload),
        }
        record["hash"] = _hash_record(record)
        line = canonical_json(record)
        if self.path is not None:
            try:
                append_jsonl(self.path, line)
            except OSError as exc:
                raise AuditLogError(f"cannot append to audit log {self.path}: {exc}") from exc
        else:
            self._memory.append(record)
        self._seq = record["seq"]
        self._last_hash = record["hash"]
        return record

    def records(self) -> list[dict[str, Any]]:
        if self.path is None:
            return list(self._memory)
        return list(iter_audit_log(self.path))


def iter_audit_log(path: str | os.PathLike[str]) -> Iterator[dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return
    with target.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("expected an audit record object")
                yield record
            except (ValueError, RecursionError) as exc:
                raise AuditLogError(f"{target}:{number}: invalid JSON: {exc}") from exc


@dataclass(frozen=True)
class AuditVerification:
    ok: bool
    records: int
    problems: tuple[str, ...]
    latest_hash: str = GENESIS_HASH


def verify_records(records: list[dict[str, Any]]) -> AuditVerification:
    problems: list[str] = []
    prev = GENESIS_HASH
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            problems.append(f"record {index}: expected an audit record object")
            continue
        if type(record.get("seq")) is not int or record["seq"] != index:
            problems.append(f"record {index}: expected seq {index}, found {record.get('seq')}")
        if record.get("prev_hash") != prev:
            problems.append(f"record {index}: prev_hash does not match previous record hash")
        if record.get("hash") != _hash_record(record):
            problems.append(f"record {index}: content hash mismatch (edited?)")
        prev = str(record.get("hash"))
    return AuditVerification(not problems, len(records), tuple(problems), latest_hash=prev)


def verify_audit_log(path: str | os.PathLike[str]) -> AuditVerification:
    target = Path(path)
    try:
        if not target.exists():
            return AuditVerification(False, 0, (f"audit log not found: {target}",))
        records = list(iter_audit_log(target))
        if not records:
            return AuditVerification(False, 0, (f"audit log is empty: {target}",))
        return verify_records(records)
    except (AuditLogError, OSError, UnicodeError, RecursionError) as exc:
        return AuditVerification(False, 0, (str(exc),))
