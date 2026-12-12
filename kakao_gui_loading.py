"""Read files and local reservation views without blocking the Tk owner."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable
from kakao_gui_constants import CLEARABLE_RESULT_STATUSES
from kakao_preflight import operation_block
from kakao_run_journal import RecoveryRun, RunJournal


@dataclass(frozen=True)
class _DocumentRead:
    token: int
    path: Path
    read: Callable[[Path], Any]
    post: Callable[[str, Any], None]
    journal: RunJournal | Future | None = None


@dataclass(frozen=True)
class RepeatDocument:
    document: Any
    previous: RecoveryRun


def check_document_history(document, journal: RunJournal | None):
    if journal is not None:
        previous = journal.recent_identical_run(document.rows)
        if previous is not None:
            return RepeatDocument(document, previous)
    return document


def choose_repeat_action(parent, previous: RecoveryRun) -> str:
    """Only explicit 'new' may admit the full file again. Closing is a cancellation."""
    if previous.is_active:
        messagebox.showwarning("같은 명단 실행 중", "이미 같은 명단을 처리하고 있습니다. 종료 후 다시 열어 주세요.", parent=parent)
        return "cancel"
    results = previous.results
    pending = len(previous.pending_row_indexes) + sum(item["status"] == "stopped" for item in results)
    retry = sum(item["status"] == "error" and item.get("retry_transport") == "macro" for item in results)
    success = sum(item["status"] in CLEARABLE_RESULT_STATUSES for item in results)
    unknown = sum(item["status"] == "unknown" for item in results)
    transferred = sum(item["status"] == "transferred" for item in results)
    other = len(previous.selected) - pending - retry - success - unknown - transferred
    dialog = tk.Toplevel(parent)
    dialog.title("같은 발송 명단 확인")
    dialog.transient(parent)
    dialog.resizable(False, False)
    body = ttk.Frame(dialog, padding=18)
    body.pack(fill="both", expand=True)
    when = datetime.fromisoformat(previous.summary.created_at).astimezone().strftime("%m월 %d일 %H:%M")
    ttk.Label(body, text=f"{when}에 같은 명단과 내용을 처리했습니다.").pack(anchor="w")
    counts = f"성공 {success}건 · 확인 필요 {unknown}건 · 미시도 {pending}건 · 화면 재시도 {retry}건"
    if transferred:
        counts += f" · 후속 실행으로 넘긴 행 {transferred}건"
    if other:
        counts += f" · 기타 {other}건"
    ttk.Label(body, text=counts).pack(anchor="w", pady=(6, 12))
    ttk.Label(body, text="남은 행을 불러오면 성공·확인 필요 행은 제외됩니다.\n"
              "전체 새 작업은 이미 처리한 대상에게도 다시 보낼 수 있습니다.").pack(anchor="w")
    actions = ttk.Frame(body)
    actions.pack(fill="x", pady=(16, 0))
    choice = "cancel"

    def choose(action: str) -> None:
        nonlocal choice
        choice = action
        dialog.destroy()

    if pending:
        ttk.Button(actions, text=f"미시도 {pending}건만 불러오기", command=lambda: choose("remaining"),
                   style="Accent.TButton").pack(side="left", padx=(0, 8))
    if retry:
        ttk.Button(actions, text=f"화면 재시도 {retry}건 불러오기", command=lambda: choose("retry")).pack(side="left", padx=(0, 8))
    ttk.Button(actions, text="전체 새 작업", command=lambda: choose("new")).pack(side="left", padx=(0, 8))
    ttk.Button(actions, text="취소", command=dialog.destroy).pack(side="right")
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    dialog.grab_set()
    dialog.wait_window()
    return choice


def _read_document(request: _DocumentRead) -> None:
    """The worker receives values and callbacks captured on the Tk thread."""
    document = None
    error = None
    try:
        document = request.read(request.path)
        journal = request.journal
        if isinstance(journal, Future):
            journal = journal.result(timeout=30)
        document = check_document_history(document, journal)
    except TimeoutError:
        error = "실행 기록 준비가 지연됩니다. 잠시 후 파일을 다시 열어 주세요."
    except Exception as exc:
        error = str(exc)
    request.post("document_load_result", (request.token, document, error))


class _CapacityReader:
    """Only the serialized workers access the store in this reader."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self.factory = factory
        self.store = None

    def view(self):
        if self.store is None:
            self.store = self.factory()
        return self.store.view()


def _read_capacity(
    token: int, reader: _CapacityReader, manual: bool,
    post: Callable[[str, Any], None],
) -> None:
    view = None
    error = None
    try:
        view = reader.view()
    except Exception as exc:
        error = str(exc)
    post("capacity_view_result", (token, view, error, manual))


class HubLoadingMixin:
    """All request and result methods run on Tk; workers only read and post.

    The host supplies ``_read_document``, ``apply_loaded_document``,
    ``set_document_loading``, and ``_new_schedule_capacity_store``. It routes
    the two result events through its existing thread-safe UI queue.
    """

    def _document_read_blocked(self) -> bool:
        return bool(operation_block(self.__dict__))

    def _set_document_read_state(self, loading: bool) -> None:
        self._document_loading = loading
        self.set_document_loading(loading)

    def request_document_load(self, candidate_path: Path | None = None) -> bool:
        """Queue the latest file choice and return before parsing starts."""
        if self.__dict__.get("_close_requested"):
            return False
        if self._document_read_blocked():
            return False
        path = candidate_path if candidate_path is not None else self.__dict__.get("file_path")
        if path is None:
            messagebox.showinfo("파일 선택", "먼저 CSV 또는 XLSX 파일을 선택해 주세요.")
            return False
        token = int(self.__dict__.get("_document_load_generation", 0)) + 1
        self._document_load_generation = token
        journal = self.__dict__.get("_journal_future" if self.__dict__.get("_journal_loading") else "run_journal")
        request = _DocumentRead(token, Path(path), self._read_document, self.post, journal)
        self._set_document_read_state(True)
        self.status_var.set(f"파일 읽는 중 · {request.path.name}")
        if self.__dict__.get("_document_load_active_token") is not None:
            self._document_load_pending_request = request
        else:
            self._start_document_read(request)
        return True

    def _start_document_read(self, request: _DocumentRead) -> None:
        self._document_load_active_token = request.token
        self._document_load_pending_request = None
        try:
            threading.Thread(
                target=_read_document, args=(request,),
                name="kakao-document-read", daemon=True,
            ).start()
        except RuntimeError as exc:
            self.handle_document_load_result((request.token, None, str(exc)))

    def cancel_document_load(self) -> None:
        """Discard queued choices and invalidate the active read's result."""
        self._document_load_generation = int(self.__dict__.get("_document_load_generation", 0)) + 1
        self._document_load_pending_request = None
        if not self.__dict__.get("_close_requested") and self.__dict__.get("_document_loading"):
            self._set_document_read_state(False)
        else:
            self._document_loading = False

    def handle_document_load_result(self, payload) -> None:
        token, document, error = payload
        if token != self.__dict__.get("_document_load_active_token"):
            return
        self._document_load_active_token = None
        pending = self.__dict__.pop("_document_load_pending_request", None)
        if self.__dict__.get("_close_requested"):
            self._document_loading = False
            return
        if self._document_read_blocked():
            if self.__dict__.get("_document_loading"):
                self._set_document_read_state(False)
            return
        if pending is not None:
            self._start_document_read(pending)
            return
        if token != self.__dict__.get("_document_load_generation"):
            return
        self._set_document_read_state(False)
        if error is not None:
            messagebox.showerror("파일 읽기 실패", str(error))
            self.log("오류", f"파일을 읽지 못했습니다: {error}")
            self.status_var.set("파일 읽기 실패 · 기존 미리보기 유지")
            return
        self.review_file_document(document, token)

    def review_file_document(self, document, token: int | None = None) -> None:
        if isinstance(document, RepeatDocument):
            action = choose_repeat_action(self, document.previous)
            if self._document_read_blocked() or (token is not None and token != self._document_load_generation):
                return
            if action in {"remaining", "retry"}:
                # Keep the chosen file as the reload source even if it was moved or renamed.
                recovery = replace(document.previous, source_path=str(document.document.source_path))
                if self.restore_run_preview(recovery, retry_only=action == "retry"):
                    self.start_at_var.set(1)
                    self.refresh_primary_action_visual()
                return
            if action != "new":
                self.status_var.set("명단 불러오기 취소 · 기존 미리보기 유지")
                return
            document = document.document
        self.apply_loaded_document(document)

    def request_schedule_capacity_refresh(self, manual: bool = False) -> bool:
        """Keep one local view read active; coalesce manual requests once."""
        if self.__dict__.get("_close_requested"):
            return False
        if self.__dict__.get("_capacity_loading"):
            if manual:
                self._capacity_refresh_pending = True
            return False
        reader = self.__dict__.get("_capacity_reader")
        if reader is None:
            reader = _CapacityReader(self._new_schedule_capacity_store)
            self._capacity_reader = reader
        token = int(self.__dict__.get("_capacity_view_generation", 0)) + 1
        self._capacity_view_generation = token
        self._capacity_loading = True
        self._capacity_read_revision = self.__dict__.get("_capacity_render_revision", 0)
        if manual:
            self.schedule_counter_detail_var.set("예약 기록 계산 중 · 현재 표시를 유지합니다.")
        try:
            threading.Thread(
                target=_read_capacity, args=(token, reader, bool(manual), self.post),
                name="kakao-capacity-view", daemon=True,
            ).start()
        except RuntimeError as exc:
            self.handle_capacity_view_result((token, None, str(exc), bool(manual)))
            return False
        return True

    def handle_capacity_view_result(self, payload) -> None:
        token, view, error, manual = payload
        if token != self.__dict__.get("_capacity_view_generation") or not self.__dict__.get("_capacity_loading"):
            return
        self._capacity_loading = False
        pending = self.__dict__.pop("_capacity_refresh_pending", False)
        if self.__dict__.get("_close_requested"):
            return
        current = self.__dict__.get("_capacity_read_revision", 0) == self.__dict__.get("_capacity_render_revision", 0)
        if not current:
            # A newer service event already painted the ledger while this
            # read was in flight. Release this reader without rolling it back.
            pass
        elif error is None:
            self.render_schedule_capacity(view)
            if manual:
                self.status_var.set("예약 기록과 현재 시각으로 슬롯을 계산했습니다.")
        else:
            self.schedule_counter_var.set("예약 기록 확인 필요 · 자동 등록 차단")
            self.schedule_counter_detail_var.set(str(error))
            if manual:
                self.status_var.set(f"예약 기록 확인 실패: {error}")
        if pending:
            self.request_schedule_capacity_refresh(manual=True)
