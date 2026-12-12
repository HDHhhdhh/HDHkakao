"""Compare a bounded reservation batch against one local receipt snapshot."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import threading

from kakao_mapping_policy import normalize_chat_match_name, resolve_chat_mapping
from kakao_schedule_journal import ScheduleJournalError, ScheduleRecord, reservation_key
from kakao_sender import MessageRow


@dataclass
class SchedulePause:
    requested: threading.Event = field(default_factory=threading.Event)
    paused: threading.Event = field(default_factory=threading.Event)
    reviewed: frozenset[tuple[str, str]] | None = None
    pause_on_focus_loss: bool = False

    def wait_at_boundary(self, context):
        if not self.requested.is_set() or context.cancel_requested:
            return
        self.paused.set()
        try:
            context.emit("status", "일시정지 · 화면을 사용해도 됩니다. 준비되면 [이어서 등록]을 누르세요.")
            while self.requested.is_set() and not context.cancel_event.wait(0.1):
                pass
        finally:
            self.paused.clear()


@dataclass(frozen=True)
class ScheduleChange:
    index: int
    row: MessageRow
    previous: ScheduleRecord

    @property
    def pair(self):
        return reservation_key(self.row), self.previous.key


@dataclass(frozen=True)
class SchedulePlan:
    deferred: frozenset[int]
    changes: tuple[ScheduleChange, ...]
    admitted: int


def _name(value):
    return "".join(normalize_chat_match_name(value).split())


def _previous_room(record, mappings):
    for event in reversed(record.events):
        if event["state"] == "submitting":
            # Never borrow identity from a prior attempt reconciled as cancelled.
            room_id = event["evidence"].get("verified_chat_id")
            if room_id:
                return str(room_id)
            break
    return resolve_chat_mapping(mappings, record.chat_name)


def plan_registrations(indexed_rows, records, mappings, *, available, now: datetime, reclaimable=frozenset()):
    """Exact receipt keys always keep the journal's existing reuse/hold behavior."""
    active = [record for record in records if not record.safe_to_submit]
    existing = {record.key for record in active}
    future = [(record, _previous_room(record, mappings))
              for record in active if datetime.fromisoformat(record.scheduled_at) > now]
    pending = []
    seen = set()
    for index, row in indexed_rows:
        room = resolve_chat_mapping(mappings, row.chat_name)
        identity = (room or _name(row.chat_name), row.scheduled_at, row.text)
        if identity in seen:
            raise ScheduleJournalError(f"{row.row_number}행과 같은 대상·본문·시각의 예약이 명단에 중복됩니다.")
        seen.add(identity)
        if reservation_key(row) not in existing:
            pending.append((index, row, room))
    pending.sort(key=lambda item: item[1].scheduled_at)
    # A stranded claim only belongs to its exact row. Never lend that
    # occupied slot to another request, even if the other row is due first.
    unclaimed = [index for index, row, _ in pending if reservation_key(row) not in reclaimable]
    deferred = frozenset(unclaimed[available:])
    changes = []
    for index, row, room in pending:
        if index in deferred:
            continue
        for previous, previous_room in future:
            same_target = (room == previous_room if room and previous_room
                           else _name(row.chat_name) == _name(previous.chat_name))
            if same_target and (previous.text == row.text
                                or datetime.fromisoformat(previous.scheduled_at) == row.scheduled_at):
                changes.append(ScheduleChange(index, row, previous))
    return SchedulePlan(deferred, tuple(changes), len(pending) - len(deferred))
