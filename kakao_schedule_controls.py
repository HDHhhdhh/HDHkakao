"""Tk reservation review, plus one pause control shared with the active worker."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from kakao_gui_screen import windows_async_key_state_reader
from kakao_schedule_journal import ScheduleJournalError
from kakao_schedule_plan import plan_registrations
from kakao_sender import schedule_datetime_for_row


def _read_plan(store_factory, rows, mappings, result):
    try:
        now = datetime.now()
        view, records, reclaimable = store_factory().snapshot(now)
        plan = plan_registrations(rows, records, mappings, available=view.available,
                                  now=now, reclaimable=reclaimable)
        result.set_result((view, plan))
    except Exception as error:
        result.set_exception(error)


def _review(app, view, plan, other_count):
    dialog = tk.Toplevel(app)
    dialog.title("예약 등록 범위 확인")
    dialog.transient(app)
    dialog.geometry("700x400")
    dialog.minsize(490, 260)
    dialog.columnconfigure(0, weight=1)
    dialog.rowconfigure(1, weight=1)
    summary = f"지금 등록 가능한 예약 {plan.admitted}건"
    if other_count:
        summary += f" · 함께 진행할 일반 발송 {other_count}건"
    ttk.Label(dialog, text=summary).grid(row=0, column=0, sticky="w", padx=16, pady=12)
    details = tk.Text(dialog, wrap="word", relief="flat", padx=12, pady=10, width=60, height=9)
    details.grid(row=1, column=0, sticky="nsew", padx=(16, 0))
    scroll = ttk.Scrollbar(dialog, command=details.yview)
    scroll.grid(row=1, column=1, sticky="ns", padx=(0, 16))
    details.configure(yscrollcommand=scroll.set)
    if plan.deferred:
        details.insert("end", f"예약 슬롯 여유 {view.available}개 · 이른 시각부터 배정합니다.\n"
                       f"나머지 {len(plan.deferred)}건은 명단에 남습니다. 슬롯이 비면 발송 시작을 다시 눌러 주세요.\n")
        if view.next_release:
            details.insert("end", f"다음 슬롯 해제 예상 {view.next_release:%m/%d %H:%M}\n")
    if plan.changes:
        details.insert("end", "\n이전 예약과 겹치는 행이 있습니다. 새로 등록해도 기존 예약은 취소되지 않습니다.\n")
        for change in plan.changes:
            row, old = change.row, change.previous
            previous = datetime.fromisoformat(old.scheduled_at)
            state = "접수 확인 필요" if old.state in ("unknown", "submitting") else "접수됨"
            details.insert("end", f"\n{row.row_number}행 · {old.chat_name} → {row.chat_name} · {state}\n"
                           f"{previous:%Y-%m-%d %H:%M} → {row.scheduled_at:%Y-%m-%d %H:%M}\n")
            if old.text == row.text:
                details.insert("end", "본문 동일\n")
            else:
                details.insert("end", f"기존 본문\n{old.text}\n이번 본문\n{row.text}\n")
    details.configure(state="disabled")
    buttons = ttk.Frame(dialog)
    buttons.grid(row=2, column=0, columnspan=2, sticky="e", padx=16, pady=12)
    choice = "cancel"

    def finish(value):
        nonlocal choice
        choice = value
        dialog.destroy()

    cancel = ttk.Button(buttons, text="취소", command=dialog.destroy)
    cancel.pack(side="left")
    if plan.changes:
        ttk.Button(buttons, text="겹치는 행 제외 후 진행", command=lambda: finish("exclude")).pack(side="left", padx=6)
    if plan.admitted or other_count:
        title = "겹치는 행도 추가 등록" if plan.changes else "가능한 건만 진행"
        ttk.Button(buttons, text=title, command=lambda: finish("proceed")).pack(side="left", padx=6)
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    dialog.grab_set()
    cancel.focus_set()
    app.wait_window(dialog)
    return choice


def select_schedule_batch(app, selected, fallback_schedule):
    """Keep the existing preflight lock while Tk processes the local check."""
    app._reviewed_schedule_changes = None
    rows = [(index, replace(row, scheduled_at=due)) for index, row in selected
            if (due := schedule_datetime_for_row(row, fallback_schedule)) is not None]
    if not rows:
        return selected
    result = Future()
    ready = tk.BooleanVar(app, False)

    def poll():
        if result.done() or app.__dict__.get("_close_requested"):
            ready.set(True)
        else:
            app.after(25, poll)

    app.status_var.set("기존 예약과 남은 슬롯을 확인하는 중…")
    try:
        threading.Thread(target=_read_plan, name="kakao-schedule-review", daemon=True,
                         args=(app._new_schedule_capacity_store, rows, dict(app.direct_mappings), result)).start()
        # Always schedule the first poll. A variable written before tkwait starts
        # does not wake it on fast local reads.
        app.after_idle(poll)
        app.wait_variable(ready)
        if app.__dict__.get("_close_requested"):
            return []
        view, plan = result.result()
    except tk.TclError:
        return []
    except Exception as error:
        reason = str(error) if isinstance(error, ScheduleJournalError) else "예약 기록을 확인한 뒤 다시 시도하세요."
        messagebox.showerror("예약 점검 실패", reason, parent=app)
        app.status_var.set("예약 점검 실패")
        return []
    excluded = set(plan.deferred)
    if plan.deferred or plan.changes:
        choice = _review(app, view, plan, len(selected) - len(rows))
        if choice == "cancel" or app.__dict__.get("_close_requested"):
            app.status_var.set("예약 등록 취소")
            return []
        if choice == "exclude":
            excluded.update(change.index for change in plan.changes)
        if excluded:
            app.log("예약 보류", f"{len(excluded)}건은 명단에 남겨 뒀습니다.")
    app._reviewed_schedule_changes = frozenset(change.pair for change in plan.changes if change.index not in excluded)
    admitted = [(index, row) for index, row in selected if index not in excluded]
    if not admitted:
        app.status_var.set("등록할 행이 없습니다. 보류한 행은 명단에 남겨 뒀습니다.")
    return admitted


def toggle_schedule_pause(app):
    control = app.__dict__.get("_schedule_pause")
    if control is None:
        return
    if control.requested.is_set():
        control.requested.clear()
        app.status_var.set("예약 등록을 계속합니다.")
    else:
        control.requested.set()
        app.status_var.set("현재 행을 마친 뒤 일시정지합니다.")


def start_schedule_controls(app, request):
    if not app.__dict__.get("_active_preview_schedule_indexes"):
        return
    control = request.schedule_pause
    control.reviewed = app.__dict__.pop("_reviewed_schedule_changes", None)
    button = app.__dict__.get("schedule_pause_button")
    if button is None:
        return
    control.pause_on_focus_loss = True
    app._schedule_pause = control
    button.state(["!disabled"])
    read_key = windows_async_key_state_reader()

    def update():
        if app.__dict__.get("_schedule_pause") is not control:
            return
        # Shift + F8 only requests a pause. Resuming always needs the button.
        if read_key and read_key(0x10) & 0x8000 and read_key(0x77) & 0x8000:
            control.requested.set()
        if control.paused.is_set():
            label = "이어서 등록"
        elif control.requested.is_set():
            label = "일시정지 취소"
        else:
            label = "예약 일시정지"
        if button.cget("text") != label:
            button.configure(text=label)
        app._schedule_pause_timer = app.after(100, update)

    update()


def finish_schedule_controls(app):
    app.__dict__.pop("_schedule_pause", None)
    timer = app.__dict__.pop("_schedule_pause_timer", None)
    if timer is not None:
        app.after_cancel(timer)
    button = app.__dict__.get("schedule_pause_button")
    if button is not None:
        button.configure(text="예약 일시정지")
        button.state(["disabled"])
