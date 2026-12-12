"""GUI/CLI reservation workflow. Native controls and OCR require no LLM."""
from datetime import datetime
from pathlib import Path
import threading
from kakao_mapping_policy import resolve_chat_mapping

from kakao_schedule_capacity import ScheduleCapacity
from kakao_schedule_evidence import begin_evidence, clear_evidence, expire_evidence
from kakao_schedule_journal import ScheduleJournal, ScheduleJournalError, reservation_key
from kakao_schedule_plan import plan_registrations
from kakao_sender import (ScheduleRegistrationResult, ScheduleNotSubmittedError, ScheduleDraftConflictError,
                          MacroSendUnknownError, MacroSendCancelled, validate_schedule_row,
                          get_foreground_window_handle, get_window_process_id, is_kakao_process_id)


class NativeScheduleSession:
    def __init__(self, journal, output, *, cancel_event=None, driver_factory=None, on_capacity=None, clock=datetime.now,
                 chat_mappings=()):
        self.journal = journal if isinstance(journal, ScheduleJournal) else ScheduleJournal(journal)
        self.capacity = ScheduleCapacity(self.journal.path)
        self.output = Path(output)
        self.cancel_event = cancel_event or threading.Event()
        self.driver_factory = driver_factory
        self.on_capacity = on_capacity
        self.clock = clock
        self.chat_mappings = dict(chat_mappings)
        self._driver = None
        self.initialized = False
        self.rows = []
        self.unresolved_keys = frozenset()
        self.accepted_keys = frozenset()
        self.reviewed_changes = None
        self._cleanup_error = ''

    def focus_left_kakao(self):
        # No key capture. Check the foreground owner only after successful cleanup.
        if self.driver_factory is not None:
            return False
        foreground = get_window_process_id(get_foreground_window_handle())
        return bool(foreground) and not is_kakao_process_id(foreground)

    @property
    def driver(self):
        if self._driver is None:
            factory = self.driver_factory
            if factory is None:
                from kakao_native_schedule import NativeScheduleDriver
                factory = NativeScheduleDriver
                expire_evidence(self.output)
            options = {"cancel_event": self.cancel_event}
            if self.chat_mappings:
                options["known_chat_ids"] = tuple(self.chat_mappings.values())
            self._driver = factory(self.output, **options)
        return self._driver

    def check(self):
        if self.cancel_event.is_set():
            raise MacroSendCancelled('예약 자동 등록이 중단됐습니다.')

    def publish_capacity(self):
        view = self.capacity.view(self.clock())
        if self.on_capacity:
            self.on_capacity(view)
        return view

    def refresh_capacity(self, chat_name=None):
        """Recalculate from local receipts; no chat or reservation-list access."""
        self.check()
        return self.publish_capacity()

    def prepare_batch(self, rows):
        self.initialized = False
        self.unresolved_keys = frozenset()
        self.accepted_keys = frozenset()
        self.check()
        self.rows = list(rows)
        records = self.journal.prepare(self.rows)
        pending = [row for row, record in zip(self.rows, records) if record.safe_to_submit]
        self.accepted_keys = frozenset(record.key for record in records
                                      if record.state in ('acknowledged', 'verified'))
        self.unresolved_keys = frozenset(record.key for record in records
                                        if record.state in ('submitting', 'unknown'))
        for row in pending:
            validate_schedule_row(row, row.scheduled_at)
            # GUI/CLI hold the shared PC UI lease. A retryable receipt proves
            # no submit boundary was crossed, so reclaim an interrupted claim
            # for this exact row before admitting the resumed batch.
            self.capacity.release_claim(reservation_key(row))
        self.refresh_capacity()
        self.capacity.ensure_capacity(len(pending), self.clock())
        if self.reviewed_changes is not None:
            plan = plan_registrations(enumerate(pending), self.journal.records(), self.chat_mappings,
                                      available=len(pending), now=self.clock())
            if any(change.pair not in self.reviewed_changes for change in plan.changes):
                raise ScheduleJournalError("점검 중 다른 예약이 추가됐습니다. 발송 시작을 눌러 차이를 다시 확인하세요.")
        if pending:
            self.driver.check_no_open_draft()
        self.initialized = True
        return pending

    def result(self, row):
        state = self.journal.get(row).state
        if state == 'verified':
            return ScheduleRegistrationResult(True, '예약 목록의 대상·시간·전체 본문 확인 완료. 동일 예약은 다시 등록하지 않습니다.', True)
        if state == 'acknowledged':
            return ScheduleRegistrationResult(False, '등록 입력과 새 접수 완료 알림 확인. 슬롯은 예약 시각까지 계산하며, 실제 발송·수신 완료를 뜻하지 않습니다.', True)
        return ScheduleRegistrationResult(False, f'이전 제출 결과 확인 필요 · {row.chat_name} · {row.scheduled_at:%Y-%m-%d %H:%M}. 이 행은 새로 등록하지 않고 보류합니다.')

    def register(self, row):
        self.check()
        state = self.journal.get(row).state
        if state in ('verified', 'acknowledged'):
            return self.result(row)
        if state in ('submitting', 'unknown'):
            raise MacroSendUnknownError('schedule_journal', RuntimeError('기존 제출 기록이 있어 재등록하지 않습니다. 해당 행의 접수 여부를 직접 확인하세요.'))
        if self._cleanup_error:
            raise ScheduleNotSubmittedError('native_cleanup', RuntimeError(self._cleanup_error))
        claimed = False
        evidence = None
        try:
            if not self.initialized:
                raise RuntimeError('예약 묶음의 사전 검사를 먼저 수행해야 합니다.')
            self.journal.assert_safe_to_submit(row)
            self.capacity.ensure_capacity(1, self.clock())
            chat_id = resolve_chat_mapping(self.chat_mappings, row.chat_name)
            if self.driver_factory is None:
                evidence = begin_evidence(self.output)
                self.driver.output = evidence
            chat, form, image = (self.driver.prepare(row, expected_chat_id=chat_id) if chat_id
                                 else self.driver.prepare(row))
            self.check()
            self.capacity.claim(reservation_key(row), row.scheduled_at, self.clock())
            claimed = True
            self.driver.submit(row, chat, form, image, self.journal)
            result = self.result(row)
            if not result.acknowledged and not result.verified:
                raise RuntimeError('새 예약 접수 완료 알림이 기록되지 않았습니다. 재등록하지 않습니다.')
            self.publish_capacity()
            self.check()
            self.driver.close_registered_chat(chat, expected_chat_name=row.chat_name)
            if evidence is not None:
                clear_evidence(evidence)
            return result
        except BaseException as error:
            record = self.journal.get(row)
            if record.state in ('acknowledged', 'verified'):
                # Errors after the receipt cannot downgrade a known outcome.
                self._cleanup_error = str(error) or type(error).__name__
                if isinstance(error, (MacroSendCancelled, InterruptedError, KeyboardInterrupt)):
                    self.cancel_event.set()
                result = self.result(row)
                return ScheduleRegistrationResult(
                    result.verified, result.detail + ' 예약 접수 후 정리에서 중단했습니다: ' + self._cleanup_error,
                    result.acknowledged, self._cleanup_error,
                )
            if record.safe_to_submit:
                if claimed:
                    self.capacity.release_claim(reservation_key(row))
                self.journal.mark_rejected_before_submit(row, evidence={'error': str(error)})
                if isinstance(error, (MacroSendCancelled, KeyboardInterrupt, InterruptedError)):
                    self.cancel_event.set()
                    raise MacroSendCancelled(str(error)) from error
                draft_conflict = isinstance(error, ScheduleDraftConflictError)
                # The user may need the prepared form to review or complete
                # this row. Never confirm a discard on a failed registration.
                stage = 'native_draft_conflict' if draft_conflict else 'native_prepare'
                raise ScheduleNotSubmittedError(stage, error) from error
            if record.state == 'submitting':
                self.journal.mark_unknown(row, evidence={'error': str(error)})
            raise MacroSendUnknownError('native_submission', error) from error
        finally:
            if evidence is not None and self._driver is not None:
                self._driver.output = self.output

    def close(self):
        if self._driver is not None:
            self._driver.close()
