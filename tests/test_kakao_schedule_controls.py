"""Synthetic schedules, clocks, windows and bridges only."""
from dataclasses import replace
from datetime import datetime, timedelta
import os
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from kakao_schedule_capacity import ScheduleCapacity
from kakao_schedule_controls import select_schedule_batch, start_schedule_controls, toggle_schedule_pause, finish_schedule_controls
from kakao_schedule_evidence import begin_evidence, clear_evidence, expire_evidence
from kakao_schedule_journal import ScheduleJournal, ScheduleJournalError, reservation_key
from kakao_schedule_plan import plan_registrations, SchedulePause
from kakao_schedule_session import NativeScheduleSession
from kakao_send_run import SendRunSupervisor
from kakao_send_service import SendPorts, SendRunRequest, SendService
from kakao_sender import MessageRow, ScheduleRegistrationResult, ScheduleNotSubmittedError


def future_row(number=2):
    due = (datetime.now() + timedelta(days=2)).replace(hour=10, minute=15, second=0, microsecond=0)
    return MessageRow(number, f"recipient {number}", "synthetic text", scheduled_at=due)


def acknowledge(journal, row):
    journal.prepare([row])
    journal.mark_submitting(row, evidence={"verified_chat_id": "123"})
    return journal.mark_acknowledged(row)


def test_plan_splits_earliest_first_and_does_not_count_existing_receipts(tmp_path):
    journal = ScheduleJournal(tmp_path / "schedule.db")
    existing = future_row()
    later = replace(future_row(3), scheduled_at=existing.scheduled_at + timedelta(hours=1))
    first = future_row(4)
    record = acknowledge(journal, existing)
    plan = plan_registrations([(0, later), (1, existing), (2, first)], [record], {},
                              available=1, now=datetime.now())
    assert plan.admitted == 1 and plan.deferred == {0}
    assert plan.changes == ()


def test_full_slots_still_allow_retry_of_the_same_interrupted_claim(tmp_path):
    capacity = ScheduleCapacity(tmp_path / "schedule.db")
    stranded = future_row()
    earlier = replace(future_row(3), scheduled_at=stranded.scheduled_at - timedelta(hours=1))
    capacity.journal.prepare([stranded])
    capacity.claim(reservation_key(stranded), stranded.scheduled_at)
    with patch("kakao_schedule_capacity.LIMIT", 1):
        view, records, reclaimable = capacity.snapshot()
        assert view.available == 0
        plan = plan_registrations([(0, earlier), (1, stranded)], records, {}, available=view.available,
                                  now=datetime.now(), reclaimable=reclaimable)
        assert plan.admitted == 1 and plan.deferred == {0}
        assert capacity.view().claimed == 1


def test_changed_registration_and_renamed_room_use_observed_id(tmp_path):
    journal = ScheduleJournal(tmp_path / "schedule.db")
    previous = future_row()
    record = acknowledge(journal, previous)
    renamed = replace(previous, chat_name="renamed", scheduled_at=previous.scheduled_at + timedelta(minutes=30))
    changed_body = replace(previous, text="revised")
    unrelated = replace(previous, chat_name="different")
    rows = list(enumerate([renamed, changed_body, unrelated]))
    plan = plan_registrations(rows, [record], {"renamed": "123", "different": "124"},
                              available=3, now=datetime.now())
    assert [change.index for change in plan.changes] == [1, 0]
    assert plan.changes[1].pair == (reservation_key(renamed), record.key)
    expired = plan_registrations(rows, [record], {}, available=3, now=previous.scheduled_at)
    assert expired.changes == ()
    with pytest.raises(ScheduleJournalError):
        plan_registrations([(0, renamed), (1, replace(renamed, chat_name="other"))], [],
                           {"renamed": "123", "other": "123"}, available=1, now=datetime.now())


def test_confirmation_cannot_authorize_an_unseen_registration(tmp_path):
    journal = ScheduleJournal(tmp_path / "schedule.db")
    original = future_row()
    change = replace(original, text="revised")
    factory = Mock()
    session = NativeScheduleSession(journal, tmp_path / "screen", driver_factory=factory)
    session.reviewed_changes = frozenset()
    old = acknowledge(journal, original)
    with pytest.raises(ScheduleJournalError, match="다른 예약"):
        session.prepare_batch([change])
    factory.assert_not_called()
    session.reviewed_changes = {(reservation_key(change), old.key)}
    assert session.prepare_batch([change]) == [change]


def test_native_success_removes_images_and_failure_stays_for_diagnosis(tmp_path):
    session = NativeScheduleSession(tmp_path / "schedule.db", tmp_path / "screen")
    session.output.mkdir()
    unrelated = session.output / "00001-private.png"
    unrelated.write_bytes(b"untouched")
    first, second = future_row(), future_row(3)
    driver = Mock()
    captures = []

    def prepare(row):
        captured = driver.output / "00002-chat-open.png"
        captured.write_bytes(b"mock-image")
        captures.append(captured)
        (driver.output / "events.jsonl").write_text("synthetic")
        if row == second:
            raise RuntimeError("cannot verify")
        return "chat", "form", captured

    driver.prepare.side_effect = prepare
    driver.submit.side_effect = lambda row, *_: acknowledge(session.journal, row)
    with patch("kakao_native_schedule.NativeScheduleDriver", return_value=driver):
        session.prepare_batch([first, second])
        assert session.register(first).acknowledged
        assert not captures[0].parent.exists()
        with pytest.raises(ScheduleNotSubmittedError):
            session.register(second)
    assert captures[1].exists() and unrelated.exists()
    expire_evidence(session.output)
    assert captures[1].exists()
    os.utime(captures[1].parent / ".kakaosender-reservation", (0, 0))
    expire_evidence(session.output)
    assert not captures[1].exists() and unrelated.exists()
    assert session.journal.get(first).state == "acknowledged"


def test_retention_never_recurses_or_deletes_unknown_files(tmp_path):
    folder = begin_evidence(tmp_path)
    other = folder / "notes.png"
    other.write_bytes(b"keep")
    nested = folder / "local"
    nested.mkdir()
    nested_file = nested / "00001-screenshot.png"
    nested_file.write_bytes(b"keep")
    clear_evidence(folder)
    assert other.exists() and nested_file.exists()
    unknown = tmp_path / ("registration-" + "b" * 32)
    unknown.mkdir()
    image = unknown / "00001-chat-open.png"
    image.write_bytes(b"keep")
    clear_evidence(unknown)
    assert image.exists()


@pytest.mark.parametrize("cancel,focus_loss", [(False, False), (False, True), (True, False)])
def test_request_only_pauses_at_a_completed_row_and_preserves_receipts(cancel, focus_loss):
    rows = [future_row(), future_row(3)]
    request = SendRunRequest(tuple(enumerate(rows)), {}, 0, 1, None, True, False)
    request.schedule_pause.reviewed = frozenset()
    request.schedule_pause.pause_on_focus_loss = True
    session = Mock()
    session.focus_left_kakao.return_value = focus_loss
    events = []
    supervisor = SendRunSupervisor(events.append)

    def register(row):
        if row == rows[0] and not focus_loss:
            request.schedule_pause.requested.set()
        return ScheduleRegistrationResult(False, "accepted", True)

    session.register.side_effect = register
    ports = SendPorts(Mock(), Mock(), Mock(return_value="send"), Mock(), Mock(), Mock(), Mock(),
                      Mock(), native_schedule_factory=Mock(return_value=session),
                      monotonic=Mock(side_effect=[0, 13, 110, 125]))
    service = SendService(ports)
    results = []
    worker = threading.Thread(target=lambda: results.append(supervisor.run(lambda ctx: service.execute(request, ctx))))
    worker.start()
    try:
        assert request.schedule_pause.paused.wait(2)
        assert session.register.call_count == 1
        if cancel:
            supervisor.request_cancel()
    finally:
        request.schedule_pause.requested.clear()
        worker.join(3)
    assert not worker.is_alive()
    assert results[0].failure is None
    records = results[0].legacy_results()
    assert records[0]["status"] == "schedule_acknowledged"
    assert records[1]["status"] == ("stopped" if cancel else "schedule_acknowledged")
    assert session.register.call_count == (1 if cancel else 2)
    if not cancel:
        assert any("0분 13초" in str(getattr(e, "payload", "")) for e in events)


def test_controls_attach_only_to_active_request_and_release_on_completion():
    request = SimpleNamespace(schedule_pause=SchedulePause())
    app = SimpleNamespace(schedule_pause_button=Mock(), status_var=Mock(), after=Mock(return_value="t"),
                          after_cancel=Mock(), _active_preview_schedule_indexes={0})
    with patch("kakao_schedule_controls.windows_async_key_state_reader", return_value=lambda _: 0x8000):
        start_schedule_controls(app, request)
    assert request.schedule_pause.requested.is_set()
    toggle_schedule_pause(app)
    assert not request.schedule_pause.requested.is_set()
    finish_schedule_controls(app)
    app.after_cancel.assert_called_once_with("t")
    toggle_schedule_pause(app)
    assert not request.schedule_pause.requested.is_set()


def test_tk_planning_runs_off_thread_and_keeps_original_row_indexes(tmp_path):
    from queue import Queue
    callbacks = Queue()
    app = SimpleNamespace(direct_mappings={}, status_var=Mock(), log=Mock(),
                          after_idle=callbacks.put, after=lambda delay, fn: callbacks.put(fn))
    schedule_path = tmp_path / "schedule.db"
    old = future_row()
    changed = replace(old, text="correction")
    retained = future_row(3)
    acknowledge(ScheduleJournal(schedule_path), old)

    def store():
        assert threading.current_thread() is not threading.main_thread()
        return ScheduleCapacity(schedule_path)

    app._new_schedule_capacity_store = store
    # Simulate Tk's tkwait and after queue with no desktop or real app data.
    done = threading.Event()
    def pump(ready):
        while not done.wait(0.002):
            callbacks.get(timeout=1)()

    app.wait_variable = pump
    with patch("kakao_schedule_controls.tk.BooleanVar",
               return_value=SimpleNamespace(set=lambda value: done.set())), \
            patch("kakao_schedule_controls._review", return_value="exclude") as review:
        admitted = select_schedule_batch(app, [(1, changed), (8, retained)], None)
    review.assert_called_once()
    assert admitted == [(8, retained)]
    assert app._reviewed_schedule_changes == frozenset()
