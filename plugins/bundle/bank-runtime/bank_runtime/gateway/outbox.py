"""Bounded result callbacks, including optional short-lived knowledge snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Awaitable, Callable

from .protocol import normalize_registered_file_ids

OUTBOX_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "not_started_cancelled",
        "execution_interrupted",
        "execution_unknown",
    }
)


class GatewayResultOutbox:
    """Persist callback receipts; never retry tool execution or store raw MCP output."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        max_attempts: int = 8,
    ) -> None:
        self.root = (
            Path(
                root
                or os.environ.get("QWENPAW_RUNTIME_TOOL_OUTBOX_ROOT")
                or "/tmp/qwenpaw-runtime-tool-outbox"
            )
            .expanduser()
            .resolve()
        )
        self.max_attempts = max(1, min(int(max_attempts), 32))
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)

    def enqueue(
        self,
        *,
        task_id: str,
        tool_call_id: str,
        status: str,
        duration_ms: int,
        error_code: str = "",
        protocol: dict[str, str] | None = None,
        knowledge_sources: list[dict[str, Any]] | None = None,
        registered_file_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        normalized_status = str(status or "").strip()
        if normalized_status not in OUTBOX_STATUSES:
            raise ValueError("unsupported tool outbox status")
        safe_task = _safe_id(task_id)
        safe_call = _safe_id(tool_call_id)
        timestamp = time.time()
        record = {
            "task_id": safe_task,
            "tool_call_id": safe_call,
            "status": normalized_status,
            "duration_ms": max(int(duration_ms), 0),
            "error_code": str(error_code or "")[:128],
            "protocol": {
                str(key): str(value)[:256] for key, value in (protocol or {}).items()
            },
            "attempts": 0,
            "created_at_epoch": timestamp,
            "updated_at_epoch": timestamp,
        }
        if knowledge_sources is not None:
            if normalized_status != "completed" or not isinstance(knowledge_sources, list) or len(knowledge_sources) > 20:
                raise ValueError("invalid knowledge snapshot")
            if len(json.dumps(knowledge_sources, ensure_ascii=False).encode()) > 65536:
                raise ValueError("knowledge snapshot too large")
            record["knowledge_sources"] = knowledge_sources
            record["knowledge_expires_at_epoch"] = timestamp + 300
        if registered_file_ids is not None:
            record["registered_file_ids"] = normalize_registered_file_ids(registered_file_ids)
        self._atomic_write(self._path(safe_task, safe_call), record)
        return record

    def pending(self, task_id: str) -> list[dict[str, Any]]:
        safe_task = _safe_id(task_id)
        records: list[dict[str, Any]] = []
        for path in sorted(self.root.glob(f"{safe_task}--*.json")):
            record = self._read(path)
            if record and "knowledge_sources" in record and record.get("knowledge_expires_at_epoch", 0) <= time.time():
                record.pop("knowledge_sources", None)
                record.pop("knowledge_expires_at_epoch", None)
                self._atomic_write(path, record)
            if record and record.get("task_id") == safe_task:
                records.append(record)
        return records

    async def flush(
        self,
        task_id: str,
        sender: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> dict[str, int]:
        delivered = pending = exhausted = 0
        for record in self.pending(task_id):
            path = self._path(record["task_id"], record["tool_call_id"])
            attempts = int(record.get("attempts") or 0)
            if attempts >= self.max_attempts:
                exhausted += 1
                continue
            try:
                await sender(dict(record))
            except Exception:  # callback failures retain safe metadata
                record["attempts"] = attempts + 1
                record["updated_at_epoch"] = time.time()
                self._atomic_write(path, record)
                pending += 1
            else:
                path.unlink(missing_ok=True)
                delivered += 1
        return {
            "delivered": delivered,
            "pending": pending,
            "exhausted": exhausted,
        }

    def remove(self, task_id: str, tool_call_id: str) -> None:
        self._path(_safe_id(task_id), _safe_id(tool_call_id)).unlink(missing_ok=True)

    def _path(self, task_id: str, tool_call_id: str) -> Path:
        digest = hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()[:24]
        path = (self.root / f"{task_id}--{digest}.json").resolve()
        if path.parent != self.root:
            raise ValueError("tool outbox path escaped root")
        return path

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _atomic_write(path: Path, record: dict[str, Any]) -> None:
        temporary = path.with_suffix(f".tmp-{os.getpid()}-{id(record)}")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True)
        os.replace(temporary, path)


def _safe_id(value: str) -> str:
    normalized = str(value or "").strip()
    if (
        not normalized
        or len(normalized) > 160
        or any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
            for char in normalized
        )
    ):
        raise ValueError("invalid tool outbox identifier")
    return normalized


__all__ = ["GatewayResultOutbox", "OUTBOX_STATUSES"]


class GatewayGuardOutbox(GatewayResultOutbox):
    """Persist only fixed Guard acknowledgement metadata; never execute tools."""
    FIELDS = frozenset({'phase', 'task_id', 'session_id', 'policy_snapshot_id', 'tool_session_id',
                        'worker_agent_id', 'tool_call_id', 'guard_decision', 'protocol_version',
                        'task_scope_id', 'capability_snapshot_hash', 'permit_id', 'permit_nonce', 'validation_error_code'})

    def enqueue_guard(self, payload: dict[str, Any]) -> None:
        if payload.get('guard_decision') not in {'allow', 'block', 'require_approval'}:
            raise ValueError('unsupported Guard decision')
        diagnostic = payload.get('validation_error_code')
        if diagnostic and (payload.get('guard_decision') != 'block' or diagnostic != 'DOCUMENT_ARGUMENT_INVALID'):
            raise ValueError('unsupported Guard validation diagnostic')
        task, call = _safe_id(str(payload['task_id'])), _safe_id(str(payload['tool_call_id']))
        record = {'task_id': task, 'tool_call_id': call, 'attempts': 0,
                  'expires_at_epoch': time.time() + 300,
                  'payload': {key: str(payload[key]) for key in self.FIELDS if key in payload}}
        self._atomic_write(self._path(task, call), record)

    async def flush(self, task_id: str, sender) -> dict[str, int]:
        delivered = pending = exhausted = 0
        for record in self.pending(task_id):
            path = self._path(record['task_id'], record['tool_call_id'])
            if float(record.get('expires_at_epoch') or 0) <= time.time():
                path.unlink(missing_ok=True)
                continue
            attempts = int(record.get('attempts') or 0)
            if attempts >= self.max_attempts:
                exhausted += 1
                continue
            try:
                await sender(dict(record['payload']))
            except Exception as exc:
                if getattr(exc, 'definitive_rejection', False):
                    path.unlink(missing_ok=True)
                    raise
                record['attempts'] = attempts + 1
                self._atomic_write(path, record)
                pending += 1
            else:
                path.unlink(missing_ok=True)
                delivered += 1
        return {'delivered': delivered, 'pending': pending, 'exhausted': exhausted}
