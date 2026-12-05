"""Surgical log amendment for gate-refused recovery edits (issue #2167).

When the precondition gate refuses ``fork``, ``restore``, or ``merge``
because of an unsettled authorization, an unresolved action slot, or a broken
reference/typo in the live event log, operators need a safe way to amend the
live tail while keeping hash chains intact and recording an audit trail.

Guarantees
----------
* **Live tail only**: compacted history in ``events_archive`` and structural
  anchors (``RUN_STARTED`` at sequence 1, ``EVENT_LOG_ANCHORED``) cannot be
  removed or rewritten.
* **Atomic hash recomputation**: surviving live events are re-sequenced and
  re-sealed from the edit point forward, keeping ``prev_hash`` and ``digest``
  contiguous, and ``action_index`` is rebuilt in the same transaction.
* **Fail-closed validation**: every candidate amendment must pass
  ``EventLog.verify()``, semantic projection (``on_unprojectable="raise"``),
  causal link integrity (``causer_event_id`` and ``caused_by``), and gate
  precondition checks before anything is persisted.
* **Audit trail**: every committed amendment appends an ``AMENDMENT`` event
  (``Origin.HUMAN``) recording the operation, reason, before/after snapshots,
  and any targeted refusal context.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from continuum.events import CAUSED_BY_TYPES, Event, EventLog, EventType, IntegrityReport
from continuum.models import Action, Origin, Run, SemanticState, StateCheckpoint, utcnow
from continuum.recovery.gate import EditPreconditionError, check_preconditions
from continuum.recovery.preconditions import EditPoint, derive
from continuum.security.hashing import make_id
from continuum.state.semantic import project
from continuum.storage.base import CheckpointNotFound, RunNotFound, Storage

__all__ = [
    "AmendOperation",
    "AmendResult",
    "RefusalTarget",
    "amend_run",
    "parse_refusal_target",
]

AmendOperation = Literal["remove-event", "insert-event", "modify-payload"]

_PROTECTED_REMOVE_TYPES = frozenset({EventType.RUN_STARTED, EventType.EVENT_LOG_ANCHORED})
_PROTECTED_INSERT_TYPES = frozenset({EventType.RUN_STARTED, EventType.EVENT_LOG_ANCHORED})
_PROTECTED_MODIFY_TYPES = frozenset({EventType.EVENT_LOG_ANCHORED})


@dataclass(frozen=True)
class RefusalTarget:
    """Identifies the refused edit whose rationale the amendment targets."""

    edit_type: Literal["fork", "restore", "merge"]
    anchor_sequence: int = 0
    candidate_sequence: int | None = None
    rationale: dict[str, Any] | None = None


@dataclass(frozen=True)
class AmendResult:
    """Structured result returned after committing a log amendment."""

    run_id: str
    operation: AmendOperation
    reason: str
    target_sequence: int
    target_event_id: str
    recomputed_from_sequence: int
    recomputed_count: int
    amendment_event: Event
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    diff: dict[str, Any]
    refusal_resolved: bool | None = None
    remaining_rationale: dict[str, Any] | None = None


class _CandidateStorageView(Storage):
    """Read-only Storage view over a proposed post-amendment event stream."""

    def __init__(
        self,
        run: Run,
        archived: Sequence[Event],
        live: Sequence[Event],
        checkpoints: Sequence[StateCheckpoint],
    ) -> None:
        self._run = run
        self._archived = tuple(archived)
        self._live = tuple(live)
        self._checkpoints = tuple(checkpoints)

    def close(self) -> None:
        return None

    def create_run(self, run: Run) -> Run:
        raise NotImplementedError

    def create_run_started(self, run: Run, *, source: Origin = Origin.DETERMINISTIC) -> Run:
        raise NotImplementedError

    def get_run(self, run_id: str) -> Run:
        if run_id != self._run.run_id:
            raise RunNotFound(run_id)
        return self._run

    def update_run(self, run: Run) -> Run:
        raise NotImplementedError

    def list_runs(self, *, limit: int | None = None) -> Sequence[Run]:
        del limit
        return (self._run,)

    def get_active_run(self) -> Run | None:
        return self._run

    def append_event(
        self,
        run_id: str,
        type: EventType,
        payload: Mapping[str, Any] | None = None,
        *,
        causer_event_id: str | None = None,
        expected_sequence: int | None = None,
        source: Origin = Origin.DETERMINISTIC,
    ) -> Event:
        raise NotImplementedError

    def read_archived_events(
        self,
        run_id: str,
        *,
        upto: int | None = None,
        rehydrate: bool = True,
    ) -> Sequence[Event]:
        del rehydrate
        if run_id != self._run.run_id:
            return ()
        if upto is None:
            return self._archived
        return tuple(e for e in self._archived if e.sequence <= upto)

    def read_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        upto: int | None = None,
        rehydrate: bool = True,
    ) -> Sequence[Event]:
        del rehydrate
        if run_id != self._run.run_id:
            return ()
        return tuple(
            e
            for e in self._live
            if e.sequence > after_sequence and (upto is None or e.sequence <= upto)
        )

    def last_sequence(self, run_id: str) -> int:
        if run_id != self._run.run_id:
            return 0
        if self._live:
            return self._live[-1].sequence
        if self._archived:
            return self._archived[-1].sequence
        return 0

    def verify_events(self, run_id: str, *, deep: bool = False) -> IntegrityReport:
        del run_id, deep
        raise NotImplementedError

    def put_version(self, state: SemanticState, *, reason: str = "", force: bool = False) -> int:
        raise NotImplementedError

    def get_version(self, run_id: str, version: int) -> SemanticState:
        raise NotImplementedError

    def latest_version(self, run_id: str) -> SemanticState | None:
        return None

    def list_versions(self, run_id: str) -> Sequence[int]:
        return ()

    def put_checkpoint(self, checkpoint: StateCheckpoint) -> StateCheckpoint:
        raise NotImplementedError

    def get_checkpoint(self, checkpoint_id: str) -> StateCheckpoint:
        for cp in self._checkpoints:
            if cp.checkpoint_id == checkpoint_id:
                return cp
        raise CheckpointNotFound(checkpoint_id)

    def latest_checkpoint(self, run_id: str) -> StateCheckpoint | None:
        if run_id != self._run.run_id or not self._checkpoints:
            return None
        return self._checkpoints[-1]

    def list_checkpoints(self, run_id: str) -> Sequence[StateCheckpoint]:
        if run_id != self._run.run_id:
            return ()
        return self._checkpoints

    def delete_checkpoint(self, checkpoint_id: str) -> None:
        raise NotImplementedError

    def append_sealed(self, event: Event) -> Event:
        raise NotImplementedError


def parse_refusal_target(
    *,
    edit_type: Literal["fork", "restore", "merge"] | None = None,
    anchor: int | None = None,
    refusal_file: str | Path | None = None,
) -> RefusalTarget | None:
    """Build a :class:`RefusalTarget` from explicit flags and/or a refusal JSON file."""
    rationale: dict[str, Any] | None = None
    file_edit_type: Literal["fork", "restore", "merge"] | None = None
    file_anchor: int | None = None
    file_candidate: int | None = None

    if refusal_file is not None:
        raw = json.loads(Path(refusal_file).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"{refusal_file}: refusal JSON must be an object")
        candidate_rationale = raw.get("rationale")
        if isinstance(candidate_rationale, Mapping):
            rationale = dict(candidate_rationale)
        elif any(
            k in raw
            for k in (
                "edit_type",
                "anchor_sequence",
                "divergence_sequence",
                "unsettled_authorizations",
                "depended_results",
                "uncertain_slots",
            )
        ):
            rationale = dict(raw)
        else:
            raise ValueError(f"{refusal_file}: refusal JSON contains no rationale object")

        raw_type = raw.get("edit_type") or rationale.get("edit_type")
        if raw_type not in ("fork", "restore", "merge"):
            raise ValueError(f"{refusal_file}: unsupported edit_type {raw_type!r}")
        file_edit_type = raw_type
        raw_anchor = rationale.get("anchor_sequence", rationale.get("divergence_sequence"))
        if raw_anchor is not None:
            file_anchor = int(raw_anchor)
        if rationale.get("candidate_sequence") is not None:
            file_candidate = int(rationale["candidate_sequence"])

    resolved_type = edit_type or file_edit_type
    if resolved_type is None:
        if anchor is not None:
            raise ValueError("--anchor requires --refusal or --refusal-file")
        return None

    resolved_anchor = anchor if anchor is not None else (file_anchor or 0)
    if resolved_anchor < 0:
        raise ValueError(f"anchor sequence must be >= 0, got {resolved_anchor}")
    return RefusalTarget(
        edit_type=resolved_type,
        anchor_sequence=resolved_anchor,
        candidate_sequence=file_candidate,
        rationale=rationale,
    )


def _deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in patch.items():
        existing = merged.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _locate_live_index(
    live: Sequence[Event],
    archived: Sequence[Event],
    *,
    sequence: int | None,
    event_id: str | None,
) -> int:
    if (sequence is None) == (event_id is None):
        raise ValueError("specify exactly one of sequence or event_id")
    if sequence is not None:
        for idx, ev in enumerate(live):
            if ev.sequence == sequence:
                return idx
        if any(ev.sequence == sequence for ev in archived):
            raise ValueError(f"cannot amend archived event at sequence {sequence}")
        raise ValueError(f"no live event at sequence {sequence}")
    for idx, ev in enumerate(live):
        if ev.event_id == event_id:
            return idx
    if any(ev.event_id == event_id for ev in archived):
        raise ValueError(f"cannot amend archived event {event_id!r}")
    raise ValueError(f"no live event with event_id {event_id!r}")


def _resolve_insert_index(
    live: Sequence[Event],
    archived: Sequence[Event],
    *,
    after_sequence: int | None,
    before_sequence: int | None,
    after_event_id: str | None,
    before_event_id: str | None,
) -> int:
    specified = [
        name
        for name, val in (
            ("after_sequence", after_sequence),
            ("before_sequence", before_sequence),
            ("after_event_id", after_event_id),
            ("before_event_id", before_event_id),
        )
        if val is not None
    ]
    if len(specified) > 1:
        raise ValueError(
            "specify at most one of after_sequence, before_sequence, after_event_id, before_event_id"
        )
    if not specified:
        return len(live)

    if after_event_id is not None:
        idx = _locate_live_index(live, archived, sequence=None, event_id=after_event_id)
        return idx + 1
    if before_event_id is not None:
        idx = _locate_live_index(live, archived, sequence=None, event_id=before_event_id)
        if live[idx].sequence == 1 and live[idx].type is EventType.RUN_STARTED:
            raise ValueError("cannot insert before RUN_STARTED at sequence 1")
        return idx
    if after_sequence is not None:
        if after_sequence == 0 and not archived:
            if live and live[0].type is EventType.RUN_STARTED:
                raise ValueError("cannot insert before RUN_STARTED at sequence 1")
            return 0
        idx = _locate_live_index(live, archived, sequence=after_sequence, event_id=None)
        return idx + 1
    assert before_sequence is not None
    idx = _locate_live_index(live, archived, sequence=before_sequence, event_id=None)
    if live[idx].sequence == 1 and live[idx].type is EventType.RUN_STARTED:
        raise ValueError("cannot insert before RUN_STARTED at sequence 1")
    return idx


def _validate_payload_shape(event_type: EventType, payload: Mapping[str, Any]) -> None:
    if (
        event_type
        in (
            EventType.ACTION_RECORDED,
            EventType.ACTION_RECONCILED,
            EventType.ACTION_COMPENSATED,
        )
        and "action" in payload
    ):
        Action.model_validate(payload["action"])


def _reseal_live(
    run_id: str,
    archived: Sequence[Event],
    live: Sequence[Event],
) -> list[Event]:
    seq = (archived[-1].sequence if archived else 0) + 1
    prev_hash = archived[-1].hash if archived else None
    sealed_list: list[Event] = []
    for event in live:
        updated = event.model_copy(
            update={"run_id": run_id, "sequence": seq, "prev_hash": prev_hash, "hash": None}
        ).sealed()
        sealed_list.append(updated)
        seq += 1
        prev_hash = updated.hash
    return sealed_list


def _validate_candidate_log(
    run_id: str,
    archived: Sequence[Event],
    sealed_live: Sequence[Event],
) -> None:
    full = [*archived, *sealed_live]
    known_ids = {e.event_id for e in full}
    for event in full:
        if event.causer_event_id is not None and event.causer_event_id not in known_ids:
            raise ValueError(
                f"event seq {event.sequence} ({event.event_id}) references missing "
                f"causer_event_id {event.causer_event_id!r}"
            )
        if event.type in CAUSED_BY_TYPES:
            caused_by = event.payload.get("caused_by")
            if isinstance(caused_by, list):
                for cid in caused_by:
                    if cid not in known_ids:
                        raise ValueError(
                            f"event seq {event.sequence} ({event.event_id}) caused_by "
                            f"references missing event id {cid!r}"
                        )
    log = EventLog()
    log.extend(full)
    report = log.verify(run_id)
    if not report.ok:
        detail = report.violations[0].detail if report.violations else "hash verification failed"
        raise ValueError(f"amended log failed hash-chain verification: {detail}")
    project(run_id, full, on_unprojectable="raise")


def _compute_diff(
    operation: AmendOperation,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> dict[str, Any]:
    if operation == "insert-event":
        return {"before": None, "after": after}
    if operation == "remove-event":
        return {"before": before, "after": None}
    assert before is not None and after is not None
    old_payload = before.get("payload", {}) or {}
    new_payload = after.get("payload", {}) or {}
    changed_keys = sorted(
        k for k in set(old_payload) | set(new_payload) if old_payload.get(k) != new_payload.get(k)
    )
    return {
        "before": before,
        "after": after,
        "changed_payload_keys": changed_keys,
    }


def amend_run(
    storage: Storage,
    run_id: str,
    *,
    operation: AmendOperation,
    reason: str,
    sequence: int | None = None,
    event_id: str | None = None,
    event_type: EventType | str | None = None,
    payload: Mapping[str, Any] | None = None,
    patch: bool = False,
    after_sequence: int | None = None,
    before_sequence: int | None = None,
    after_event_id: str | None = None,
    before_event_id: str | None = None,
    causer_event_id: str | None = None,
    source: Origin = Origin.HUMAN,
    timestamp: datetime | None = None,
    refusal: RefusalTarget | None = None,
    carry_forward: Collection[str] | None = None,
    allow_partial: bool = False,
) -> AmendResult:
    """Apply a validated, hash-recomputed amendment to ``run_id``'s live log."""
    if not reason or not reason.strip():
        raise ValueError("an amendment requires a non-empty --reason for the audit trail")

    run = storage.get_run(run_id)
    archived = list(storage.read_archived_events(run_id))
    live = list(storage.read_events(run_id))
    checkpoints = list(storage.list_checkpoints(run_id))

    before_snapshot: dict[str, Any] | None = None
    after_snapshot: dict[str, Any] | None = None
    audit_causer_id: str | None = None

    if operation == "remove-event":
        idx = _locate_live_index(live, archived, sequence=sequence, event_id=event_id)
        target = live[idx]
        if target.type in _PROTECTED_REMOVE_TYPES:
            raise ValueError(
                f"cannot remove protected structural event {target.type.value} "
                f"at sequence {target.sequence}"
            )
        target_seq = target.sequence
        target_event_id = target.event_id
        before_snapshot = target.model_dump(mode="json")

        # Removing a completed action referenced by a surviving step must
        # pass the same depended_results precondition check as other edits.
        if target.type in (
            EventType.ACTION_RECORDED,
            EventType.ACTION_RECONCILED,
            EventType.ACTION_COMPENSATED,
        ):
            raw_key = target.payload.get("key")
            pre_derivation = derive(
                storage,
                EditPoint(
                    run_id=run_id,
                    anchor_sequence=max(0, target.sequence - 1),
                    candidate_sequence=live[-1].sequence,
                ),
            )
            carry_set = {str(x) for x in (carry_forward or ())}
            blocking = [
                item
                for item in pre_derivation.depended_results
                if item.sequence == target.sequence
                or (raw_key is not None and item.key == str(raw_key))
            ]
            unaccounted = [
                item
                for item in blocking
                if not (
                    item.key in carry_set
                    or item.action_id in carry_set
                    or str(item.sequence) in carry_set
                )
            ]
            if unaccounted:
                check_preconditions(
                    storage,
                    run_id,
                    anchor=max(0, target.sequence - 1),
                    candidate=live[-1].sequence,
                    edit_type="restore",
                    carry_forward=carry_forward,
                )

        candidate_raw = live[:idx] + live[idx + 1 :]
        edit_idx = idx
    elif operation == "insert-event":
        if event_type is None:
            raise ValueError("insert-event requires event_type")
        parsed_type = (
            event_type if isinstance(event_type, EventType) else EventType(str(event_type))
        )
        if parsed_type in _PROTECTED_INSERT_TYPES:
            raise ValueError(f"cannot insert protected structural event type {parsed_type.value}")
        insert_payload = dict(payload or {})
        _validate_payload_shape(parsed_type, insert_payload)
        idx = _resolve_insert_index(
            live,
            archived,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            after_event_id=after_event_id,
            before_event_id=before_event_id,
        )
        new_event = Event(
            event_id=make_id("event"),
            run_id=run_id,
            sequence=(
                live[idx].sequence
                if idx < len(live)
                else (
                    live[-1].sequence + 1
                    if live
                    else (archived[-1].sequence + 1 if archived else 1)
                )
            ),
            type=parsed_type,
            timestamp=timestamp or utcnow(),
            payload=insert_payload,
            causer_event_id=causer_event_id,
            source=source,
        )
        candidate_raw = [*live[:idx], new_event, *live[idx:]]
        edit_idx = idx
        target_event_id = new_event.event_id
        audit_causer_id = new_event.event_id
    elif operation == "modify-payload":
        idx = _locate_live_index(live, archived, sequence=sequence, event_id=event_id)
        target = live[idx]
        if target.type in _PROTECTED_MODIFY_TYPES:
            raise ValueError(
                f"cannot modify protected structural event {target.type.value} "
                f"at sequence {target.sequence}"
            )
        if payload is None:
            raise ValueError("modify-payload requires payload")
        updated_payload = _deep_merge(target.payload, payload) if patch else dict(payload)
        _validate_payload_shape(target.type, updated_payload)
        before_snapshot = target.model_dump(mode="json")
        modified = target.model_copy(update={"payload": updated_payload, "hash": None})
        candidate_raw = [*live[:idx], modified, *live[idx + 1 :]]
        edit_idx = idx
        target_seq = target.sequence
        target_event_id = target.event_id
        audit_causer_id = target.event_id
    else:
        raise ValueError(f"unsupported amendment operation: {operation!r}")

    sealed_live = _reseal_live(run_id, archived, candidate_raw)
    _validate_candidate_log(run_id, archived, sealed_live)

    if operation in ("insert-event", "modify-payload"):
        after_snapshot = sealed_live[edit_idx].model_dump(mode="json")
        target_seq = sealed_live[edit_idx].sequence

    recomputed_from = (
        sealed_live[edit_idx].sequence
        if edit_idx < len(sealed_live)
        else (
            sealed_live[-1].sequence if sealed_live else (archived[-1].sequence if archived else 0)
        )
    )
    recomputed_count = max(0, len(sealed_live) - edit_idx)

    refusal_resolved: bool | None = None
    remaining_rationale: dict[str, Any] | None = None
    refusal_record: dict[str, Any] | None = None

    if refusal is not None:
        candidate_view = _CandidateStorageView(run, archived, sealed_live, checkpoints)
        try:
            check_preconditions(
                candidate_view,
                run_id,
                anchor=refusal.anchor_sequence,
                edit_type=refusal.edit_type,
                carry_forward=carry_forward,
            )
            refusal_resolved = True
        except EditPreconditionError as exc:
            if not allow_partial:
                raise
            refusal_resolved = False
            remaining_rationale = dict(exc.rationale)
        refusal_record = {
            "edit_type": refusal.edit_type,
            "anchor_sequence": refusal.anchor_sequence,
            "resolved": refusal_resolved,
            **(
                {"candidate_sequence": refusal.candidate_sequence}
                if refusal.candidate_sequence is not None
                else {}
            ),
            **({"target_rationale": refusal.rationale} if refusal.rationale is not None else {}),
            **(
                {"remaining_rationale": remaining_rationale}
                if remaining_rationale is not None
                else {}
            ),
        }

    diff_summary = _compute_diff(operation, before_snapshot, after_snapshot)
    amendment_payload: dict[str, Any] = {
        "operation": operation,
        "reason": reason.strip(),
        "target_sequence": target_seq,
        "target_event_id": target_event_id,
        "before": before_snapshot,
        "after": after_snapshot,
        "diff": diff_summary,
        "recomputed_from_sequence": recomputed_from,
        "recomputed_count": recomputed_count,
    }
    if refusal_record is not None:
        amendment_payload["refusal"] = refusal_record

    storage.replace_live_events(run_id, sealed_live)
    amendment_event = storage.append_event(
        run_id,
        EventType.AMENDMENT,
        amendment_payload,
        causer_event_id=audit_causer_id,
        source=Origin.HUMAN,
    )
    return AmendResult(
        run_id=run_id,
        operation=operation,
        reason=reason.strip(),
        target_sequence=target_seq,
        target_event_id=target_event_id,
        recomputed_from_sequence=recomputed_from,
        recomputed_count=recomputed_count,
        amendment_event=amendment_event,
        before=before_snapshot,
        after=after_snapshot,
        diff=diff_summary,
        refusal_resolved=refusal_resolved,
        remaining_rationale=remaining_rationale,
    )
