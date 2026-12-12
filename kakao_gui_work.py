"""Work board and roster editor. Always transfer plans through the normal preview."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from kakao_document import PreviewDocument
from kakao_mapping_policy import normalize_chat_match_name, resolve_chat_mapping
from kakao_run_journal import RunJournalError
from kakao_work import (BILL, DEFAULTS, EXAM, FOLLOWUP, NOTICE, Contact, WorkError,
                        WorkStore, contact_suggestions, create_plan, current_account)

STATUS = {"sent": "발송", "direct_sent": "접수", "schedule_acknowledged": "예약 접수",
          "scheduled": "예약 등록", "error": "실패", "unknown": "확인 필요",
          "running": "진행 중", "stopped": "미시도", "skipped": "건너뜀"}


def show_board(app, tab=0):
    if app.action_block("edit") or app.__dict__.get("_journal_loading"):
        app.status_var.set("현재 작업이 끝나면 업무를 열 수 있습니다.")
        return
    if app.__dict__.get("_journal_error") or app.run_journal is None:
        messagebox.showwarning("업무", "실행 기록을 열 수 없습니다. 연결된 발송 결과를 확인한 뒤 다시 여세요.", parent=app)
        return
    try:
        store = WorkStore(current_account(app.direct_config.credential_vault))
        WorkBoard(app, store, tab)
    except WorkError as exc:
        messagebox.showwarning("업무", str(exc), parent=app)
    except (OSError, sqlite3.Error, RunJournalError, ValueError):
        messagebox.showerror("업무", "저장된 업무와 실행 기록을 확인할 수 없습니다.", parent=app)


def table(parent, columns):
    box = ttk.Frame(parent)
    box.pack(fill="both", expand=True, pady=(8, 6))
    tree = ttk.Treeview(box, columns=[name for name, _ in columns], show="headings", height=6)
    zoom = max(1, float(tree.tk.call("tk", "scaling")) * .75)
    for name, width in columns:
        tree.heading(name, text=name, anchor="w")
        tree.column(name, width=round(width * zoom), minwidth=round(width * zoom * .7))
    scrollbar = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
    horizontal = ttk.Scrollbar(box, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
    horizontal.pack(side="bottom", fill="x")
    scrollbar.pack(side="right", fill="y")
    tree.pack(fill="both", expand=True)
    return tree


def bar(parent):
    frame = ttk.Frame(parent)
    frame.pack(fill="x", pady=4)
    return frame


def field(parent, label, variable, width=14, choices=None):
    ttk.Label(parent, text=label).pack(side="left", padx=(0, 5))
    if choices is not None:
        widget = ttk.Combobox(parent, textvariable=variable, width=width, values=choices)
    else:
        widget = ttk.Entry(parent, textvariable=variable, width=width)
    if 19 <= width < 36:
        widget.configure(width=6)
    widget.pack(side="left", padx=(0, 12), expand=width >= 19, fill="x" if width >= 19 else "none")
    return widget


def fill_text(box, value):
    box.delete("1.0", "end")
    box.insert("1.0", value)


class WorkBoard(tk.Toplevel):
    def __init__(self, app, store, tab=0):
        super().__init__(app)
        self.app = app
        self.store = store
        self.title("업무 · KakaoSender")
        self.transient(app)
        zoom = max(1, float(self.tk.call("tk", "scaling")) * .75)
        width = min(round(1080 * zoom), self.winfo_screenwidth()-48)
        height = min(round(720 * zoom), self.winfo_screenheight()-round(108 * zoom))
        self.geometry(f"{width}x{height}")
        self.minsize(min(width, round(840 * zoom)), min(height, round(580 * zoom)))
        self.book = ttk.Notebook(self)
        self.book.pack(fill="both", expand=True, padx=12, pady=12)
        for label, build in (("남은 업무", self.build_tasks), ("학생·보호자", self.build_contacts),
                             ("명단 만들기", self.build_planner)):
            page = ttk.Frame(self.book, padding=12)
            self.book.add(page, text=label)
            build(page)
        self.plans = []
        self.settings = {}
        self.drafts = {}
        self.active_kind = None
        try:
            self.reload()
        except Exception:
            self.destroy()
            raise
        self.book.select(tab)
        self.grab_set()

    def guard(self, action):
        try:
            if current_account(self.app.direct_config.credential_vault) != self.store.account:
                self.destroy()
                raise WorkError("태블릿 계정이 바뀌었습니다. 업무를 다시 여세요.")
            action()
        except (RunJournalError, ValueError) as exc:
            messagebox.showwarning("업무 확인", str(exc), parent=self if self.winfo_exists() else self.app)
        except (sqlite3.Error, OSError):
            messagebox.showerror("업무 저장소", "기록을 읽거나 저장하지 못했습니다. 새로고침 후 확인하세요.", parent=self)

    def button(self, parent, label, callback, primary=False):
        widget = ttk.Button(parent, text=label, command=lambda: self.guard(callback),
                            style="Accent.TButton" if primary else "Compact.TButton")
        widget.pack(side="right" if primary else "left", padx=(0, 6))
        return widget

    def reload(self, key=None):
        previous = self.current_plan()
        failed = self.store.import_spoiler()
        plans = self.store.plans()
        for plan in plans:
            self.store.reconcile(plan, self.app.run_journal)
        contacts = self.store.get("contacts", {})
        settings = self.store.get("templates", {})
        self.plans, self.contacts, self.settings = plans, contacts, settings
        self.refresh_contacts()
        if not self.kind.get():
            self.kind.set(EXAM)
        self.choose.configure(values=[f"{p.title}   ·   남음 {p.remaining()}/{len(p.tasks)}   #{len(self.plans)-i}"
                                      for i, p in enumerate(self.plans)])
        if self.plans:
            target = key or (previous.key if previous else None)
            self.choose.current(next((i for i, p in enumerate(self.plans) if p.key == target), 0))
        else:
            self.choose.set("")
        self.refresh_tasks()
        if failed:
            messagebox.showwarning("Spoiler", f"가져오지 못한 업무 {failed}건을 원래 위치에 보관했습니다.", parent=self)

    def build_tasks(self, page):
        top = bar(page)
        self.choose = ttk.Combobox(top, state="readonly", width=10)
        self.choose.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.choose.bind("<<ComboboxSelected>>", lambda _: self.refresh_tasks())
        self.only_open = tk.BooleanVar(self, True)
        ttk.Checkbutton(top, text="미완료만", variable=self.only_open, command=self.refresh_tasks).pack(side="left", padx=8)
        self.button(top, "새로고침", self.reload)
        self.button(top, "완료 내역 정리", self.remove_done)
        self.button(top, "새 업무", lambda: self.book.select(2), True)
        search = bar(page)
        self.query = tk.StringVar(self)
        field(search, "학생·입금자·내용", self.query, 22)
        self.filter = tk.StringVar(self, "전체")
        self.kind_filter = ttk.Combobox(search, textvariable=self.filter, width=10,
                                        values=("전체", "청구 대상", "감사 대상"), state="readonly")
        self.kind_filter.pack(side="left", padx=(0, 6))
        self.kind_filter.bind("<<ComboboxSelected>>", lambda _: self.refresh_tasks())
        self.summary = ttk.Label(search, style="Muted.TLabel")
        self.summary.pack(side="right")
        self.tasks = table(page, [("학생 / 대화방", 180), ("수신자", 145), ("입금자", 94),
                                  ("금액", 80), ("처리 내역", 220), ("다음 할 일", 130)])
        self.query.trace_add("write", lambda *_: self.refresh_tasks())
        self.tasks.bind("<<TreeviewSelect>>", lambda _: self.detail())
        self.info = ScrolledText(page, wrap="word", height=5, font=("Malgun Gothic", 10), state="disabled")
        self.info.pack(fill="x", pady=5)
        actions = bar(page)
        self.button(actions, "처리 완료", lambda: self.change("done"))
        self.button(actions, "다시 열기", lambda: self.change("open"))
        self.button(actions, "직접 처리", lambda: self.change("manual"))
        self.assign_button = self.button(actions, "대상 지정", self.assign)
        self.paid_button = self.button(actions, "입금 확인", lambda: self.change("paid"))
        self.undo_paid = self.button(actions, "입금 확인 취소", lambda: self.change("unpaid"))
        self.preview = self.button(actions, "발송 미리보기", self.open_preview, True)
        ttk.Label(page, text="선택한 행만 준비합니다. 선택이 없으면 화면에 보이는 발송 가능 행을 준비합니다.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))

    def current_plan(self):
        index = self.choose.current()
        return self.plans[index] if 0 <= index < len(self.plans) else None

    def remove_done(self):
        plan = self.current_plan()
        if not plan:
            return
        count = len(plan.tasks) - plan.remaining()
        if not count:
            raise WorkError("이 업무에 완료된 항목이 없습니다.")
        if messagebox.askyesno("완료 내역 정리",
                f"‘{plan.title}’에서 완료한 {count}건을 삭제할까요? 검색으로 숨긴 완료 항목도 삭제됩니다.\n"
                "실행 기록과 Spoiler 원본은 유지됩니다. 삭제한 업무는 복구할 수 없습니다.",
                parent=self, default="no"):
            self.store.remove_done(plan)
            self.reload()

    def refresh_tasks(self):
        plan = self.current_plan()
        self.tasks.delete(*self.tasks.get_children())
        self.detail()
        for button in (self.paid_button, self.undo_paid):
            button.state(["!disabled"] if plan and plan.kind == BILL else ["disabled"])
        self.assign_button.state(["!disabled"] if plan and plan.kind in (BILL, NOTICE) else ["disabled"])
        self.kind_filter.configure(state="readonly" if plan and plan.kind == BILL else "disabled")
        if not plan or plan.kind != BILL:
            self.filter.set("전체")
        self.preview.state(["disabled"])
        if not plan:
            self.summary.configure(text="명단 만들기에서 첫 업무를 등록하세요.")
            return
        query = self.query.get().casefold().strip()
        for i, task in enumerate(plan.tasks):
            action = task.action(plan.kind)
            if self.only_open.get() and action == "완료":
                continue
            if self.filter.get() != "전체" and (not task.ready(plan.kind) or
                                              task.paid != (self.filter.get() == "감사 대상")):
                continue
            history = " · ".join(f"{s.label} {STATUS.get(s.status, '대기')}" for s in task.steps)
            if plan.kind == FOLLOWUP:
                history = task.note.splitlines()[0]
            if task.paid:
                history = "입금 확인 · " + history
            values = (task.students, task.target or "미지정", task.payer, f"{task.amount:,}" if task.amount else "",
                      history, action)
            if query and query not in (" ".join(values) + task.note).casefold():
                continue
            self.tasks.insert("", "end", iid=str(i), values=values)
            if task.ready(plan.kind):
                self.preview.state(["!disabled"])
        summary = f"{plan.kind}   ·   전체 {len(plan.tasks)}건   ·   남음 {plan.remaining()}건"
        if plan.kind == BILL:
            unpaid = [t for t in plan.tasks if not t.paid and not t.done]
            summary = f"입금 미확인 {len(unpaid)}건 · {sum(t.amount for t in unpaid):,}원   ·   남음 {plan.remaining()}건"
        self.summary.configure(text=summary)

    def detail(self):
        self.info.configure(state="normal")
        value = ""
        if self.tasks.selection():
            task = self.current_plan().tasks[int(self.tasks.selection()[0])]
            value = task.note or "\n\n".join(
                f"[{s.label}] {s.due.replace('T', ' ')[:16]}\n{s.text}" for s in task.steps)
        fill_text(self.info, value)
        self.info.configure(state="disabled")

    def change(self, action):
        if not self.tasks.selection():
            raise WorkError("처리할 행을 선택하세요.")
        plan = self.current_plan()
        # Edit a fresh copy. A failed write must not change the visible state.
        fresh = self.store.get_plan(plan.key)
        if fresh.revision != plan.revision:
            raise WorkError("업무가 변경되었습니다. 새로고침 후 다시 시도하세요.")
        selection = self.tasks.selection()
        for item in selection:
            task = fresh.tasks[int(item)]
            if any(s.status == "running" for s in task.steps):
                raise WorkError("실행 중인 업무는 결과 확인 후 변경하세요.")
            if action in ("paid", "unpaid"):
                task.paid = action == "paid"
            else:
                task.done = action == "done"
                task.manual = action == "manual" or fresh.kind == FOLLOWUP
        self.store.save(fresh)
        if action in ("paid", "unpaid"):
            self.filter.set("전체")
        self.reload(fresh.key)
        self.tasks.selection_set(*(i for i in selection if self.tasks.exists(i)))

    def assign(self):
        if len(self.tasks.selection()) != 1:
            raise WorkError("이번 수신자를 지정할 항목 한 건을 선택하세요.")
        plan = self.current_plan()
        index = int(self.tasks.selection()[0])
        dialog = tk.Toplevel(self)
        dialog.title("이번 업무만 수신자 지정")
        dialog.transient(self)
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=plan.tasks[index].students).pack(anchor="w")
        name = tk.StringVar(dialog)
        field(bar(panel), "보호자", name, 36, sorted(self.app.direct_mappings))

        def close():
            dialog.destroy()
            self.grab_set()

        def select(student):
            fresh = self.store.get_plan(plan.key)
            if fresh.revision != plan.revision:
                raise WorkError("업무가 변경되었습니다. 새로고침 후 다시 시도하세요.")
            fresh.assign(index, name.get().strip(), self.app.direct_mappings, student=student)
            self.store.save(fresh)
            close()
            self.reload(plan.key)

        buttons = bar(panel)
        self.button(buttons, "학생 경유", lambda: select(True))
        self.button(buttons, "보호자 지정", lambda: select(False), True)
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.grab_set()

    def open_preview(self):
        plan = self.current_plan()
        if not plan or self.store.get_plan(plan.key).revision != plan.revision:
            raise WorkError("업무가 변경되었습니다. 새로고침 후 다시 시도하세요.")
        selected = self.tasks.selection() or self.tasks.get_children()
        rows = plan.preview({int(i) for i in selected})
        if not rows:
            raise WorkError("선택한 항목에 발송할 메시지가 없습니다.")
        app = self.app
        if app.action_block("edit") or app.__dict__.get("_auto_match_loading"):
            raise WorkError("현재 명단의 읽기와 매칭이 끝난 뒤 다시 시도하세요.")
        plan.validate_selection(list(enumerate(rows)), app.direct_mappings)
        if app.rows and not messagebox.askyesno("미리보기 교체",
                f"현재 미리보기를 업무 명단 {len(rows)}건으로 바꿀까요? 저장하지 않은 편집 내용은 사라집니다.",
                parent=self, default="no"):
            return
        app.cancel_cell_edit()
        app.common_schedule_var.set(False)
        app.schedule_at_var.set("")
        app.start_at_var.set(1)
        app.apply_loaded_document(PreviewDocument(None, tuple(rows)), work_plan=plan)
        app.status_var.set(f"업무 명단 {len(rows)}건 준비 · 수신자와 발송 방식을 확인하세요.")
        self.destroy()

    def build_contacts(self, page):
        row = bar(page)
        self.student, self.guardian, self.payer = (tk.StringVar(self) for _ in range(3))
        names = sorted(self.app.direct_mappings)
        field(row, "학생", self.student, 19, names)
        field(row, "보호자", self.guardian, 19, names)
        field(row, "입금자", self.payer, 10)
        self.button(row, "저장", self.save_contact, True)
        filters = bar(page)
        self.contact_query = tk.StringVar(self)
        self.roster_only = tk.BooleanVar(self)
        field(filters, "대화명·입금자 검색", self.contact_query, 20)
        ttk.Checkbutton(filters, text="현재 명단만", variable=self.roster_only,
                        command=self.refresh_contacts).pack(side="left", padx=6)
        self.button(filters, "새로고침", self.reload)
        self.contact_summary = ttk.Label(page, style="Muted.TLabel")
        self.contact_summary.pack(anchor="w", pady=4)
        self.people = table(page, [("학생 대화명", 230), ("보호자 대화명", 230), ("입금자", 145), ("연결", 145)])
        self.contact_query.trace_add("write", lambda *_: self.refresh_contacts())
        self.people.bind("<<TreeviewSelect>>", lambda _: self.fill_contact())
        ttk.Label(page, text="이 PC의 대화명에서 찾은 후보입니다. 현재 계정에서 관계를 저장해야 보호자 발송에 사용합니다.",
                  style="Muted.TLabel", wraplength=760).pack(anchor="w", pady=4)
        buttons = bar(page)
        self.button(buttons, "후보 전체 선택", self.select_suggestions)
        self.button(buttons, "선택 후보 저장", self.save_suggestions)
        self.button(buttons, "저장 관계 삭제", self.remove_contacts)
        self.button(buttons, "선택 학생으로 명단 만들기", self.plan_contacts, True)

    def refresh_contacts(self):
        self.people.delete(*self.people.get_children())
        self.student.set("")
        self.guardian.set("")
        self.payer.set("")
        self.suggestions = contact_suggestions(self.app.direct_mappings, self.contacts, self.app.rows)
        self.display_contacts = {k: Contact(**v) for k, v in self.contacts.items()}
        for key, item in self.suggestions.items():
            self.display_contacts[key] = Contact(item.student, item.guardian, "", item.guardian_id)
        query = normalize_chat_match_name(self.contact_query.get())
        roster = {normalize_chat_match_name(row.chat_name) for row in self.app.rows}
        pairs = missing = 0
        for key, contact in sorted(self.display_contacts.items()):
            if self.roster_only.get() and key not in roster:
                continue
            if query and query not in normalize_chat_match_name(" ".join((contact.student, contact.guardian, contact.payer))):
                continue
            if key in self.suggestions:
                state = "연결 후보" if contact.guardian_id else "보호자 미지정"
                pairs += bool(contact.guardian_id)
                missing += not contact.guardian_id
            else:
                room = resolve_chat_mapping(self.app.direct_mappings, contact.guardian)
                state = "저장됨" if room and room == contact.guardian_id else "보호자 확인"
            self.people.insert("", "end", iid=key, values=(contact.student, contact.guardian, contact.payer, state))
        count = len(self.people.get_children())
        self.contact_summary.configure(text=f"표시 {count}명   ·   저장한 관계 {count-pairs-missing}건   ·   "
                                           f"연결 후보 {pairs}건   ·   보호자 미지정 {missing}명")

    def fill_contact(self):
        if len(self.people.selection()) == 1:
            contact = self.display_contacts[self.people.selection()[0]]
            self.student.set(contact.student)
            self.guardian.set(contact.guardian)
            self.payer.set(contact.payer)
        else:
            self.student.set("")
            self.guardian.set("")
            self.payer.set("")

    def commit_contacts(self, updates):
        self.store.save_settings("contacts", updates, self.contacts)
        self.contacts = updates
        self.refresh_contacts()

    def save_contact(self):
        student = self.student.get().strip()
        guardian = self.guardian.get().strip()
        room = resolve_chat_mapping(self.app.direct_mappings, guardian) if guardian else ""
        if not student or (guardian and not room):
            raise WorkError("학생 대화명을 입력하고, 보호자는 등록된 대화명에서 선택하세요.")
        if room and (room == resolve_chat_mapping(self.app.direct_mappings, student)
                     or normalize_chat_match_name(student) == normalize_chat_match_name(guardian)):
            raise WorkError("학생과 보호자가 같은 방입니다. 학생 경유는 명단을 만들 때 선택하세요.")
        key = normalize_chat_match_name(student)
        if key in self.suggestions:
            self.check_suggestions([key])
        updated = dict(self.contacts)
        updated[key] = asdict(Contact(student, guardian, self.payer.get().strip(), room))
        self.commit_contacts(updated)

    def remove_contacts(self):
        selection = self.people.selection()
        if not selection or any(key not in self.contacts for key in selection):
            raise WorkError("저장한 관계만 선택하세요. 연결 후보는 이 PC의 대화명에서 표시합니다.")
        if messagebox.askyesno("관계 삭제", f"선택한 관계 {len(selection)}건을 삭제할까요?\n기존 대화명과 방 ID는 유지됩니다.",
                                             parent=self, default="no"):
            self.commit_contacts({k:v for k,v in self.contacts.items() if k not in selection})

    def select_suggestions(self):
        keys = [k for k in self.people.get_children() if k in self.suggestions and self.suggestions[k].guardian_id]
        if not keys:
            raise WorkError("표시된 명단에 저장할 연결 후보가 없습니다.")
        self.people.selection_set(*keys)

    def check_suggestions(self, keys):
        current = contact_suggestions(self.app.direct_mappings, self.contacts, self.app.rows)
        if any(current.get(k) != self.suggestions[k] for k in keys):
            raise WorkError("대화명이나 방 ID가 변경되었습니다. 새로고침 후 다시 확인하세요.")

    def save_suggestions(self):
        keys = self.people.selection()
        if not keys or any(k not in self.suggestions or not self.suggestions[k].guardian_id for k in keys):
            raise WorkError("‘연결 후보’로 표시된 행만 선택하세요.")
        if not messagebox.askyesno("보호자 관계 저장",
                f"선택한 {len(keys)}쌍을 현재 계정에 저장할까요?\n저장 후 보호자 명단을 만들 때 이 관계를 사용합니다.",
                default="no", parent=self):
            return
        if current_account(self.app.direct_config.credential_vault) != self.store.account:
            raise WorkError("태블릿 계정이 변경되었습니다. 업무를 다시 여세요.")
        self.check_suggestions(keys)
        self.commit_contacts({**self.contacts, **{k: asdict(self.display_contacts[k]) for k in keys}})

    def plan_contacts(self):
        if not self.people.selection():
            raise WorkError("명단에 넣을 학생을 선택하세요.")
        fill_text(self.roster, "\n".join(self.display_contacts[k].student for k in self.people.selection()))
        self.book.select(2)

    def build_planner(self, page):
        top = bar(page)
        self.kind, self.title_var = tk.StringVar(self), tk.StringVar(self)
        field(top, "업무 유형", self.kind, 22, list(DEFAULTS)).configure(state="readonly")
        self.kind.trace_add("write", lambda *_: self.load_template())
        field(top, "업무 이름", self.title_var, 26)
        self.options = bar(page)
        self.day = tk.StringVar(self, str(date.today() + timedelta(days=2)))
        self.before, self.after = tk.StringVar(self, "22:15"), tk.StringVar(self, "10:15")
        self.forward = tk.BooleanVar(self)
        self.hint = ttk.Label(page, style="Muted.TLabel", wraplength=790)
        self.hint.pack(fill="x", pady=5)
        columns = ttk.Frame(page)
        columns.pack(fill="both", expand=True, pady=6)
        columns.columnconfigure(0, weight=2, uniform="list")
        columns.columnconfigure(1, weight=3, uniform="list")
        columns.rowconfigure((1, 3), weight=1)
        ttk.Label(columns, text="학생 대화명 · 엑셀에서 여러 열 붙여넣기 가능").grid(row=0, column=0, sticky="w")
        self.roster = ScrolledText(columns, width=20, height=6, wrap="none", font=("Malgun Gothic", 10))
        self.roster.grid(row=1, column=0, rowspan=3, sticky="nsew", padx=(0, 10), pady=5)
        self.texts = []
        self.labels = []
        for row in (0, 2):
            label = ttk.Label(columns)
            label.grid(row=row, column=1, sticky="w")
            box = ScrolledText(columns, width=25, height=5, wrap="word", font=("Malgun Gothic", 10))
            box.grid(row=row+1, column=1, sticky="nsew", pady=5)
            self.labels.append(label)
            self.texts.append(box)
        buttons = bar(page)
        self.button(buttons, "현재 명단 가져오기", self.copy_roster)
        self.button(buttons, "현재 문구 가져오기", self.copy_messages)
        self.button(buttons, "템플릿 저장", self.save_template)
        self.button(buttons, "업무 만들기", self.create, True)

    def copy_roster(self):
        names = list(dict.fromkeys(r.chat_name for r in self.app.rows))
        if not names:
            raise WorkError("먼저 CSV를 여세요.")
        fill_text(self.roster, "\n".join(names))

    def copy_messages(self):
        texts = list(dict.fromkeys(row.text for row in self.app.rows if row.text.strip()))
        if not texts:
            raise WorkError("현재 미리보기에 문구가 없습니다.")
        for box, text in zip(self.texts, texts):
            fill_text(box, text)

    def load_template(self):
        kind = self.kind.get()
        if not kind:
            return
        if self.active_kind:
            self.drafts[self.active_kind] = dict(texts=self.messages(), title=self.title_var.get(),
                                                  evening=self.before.get(), morning=self.after.get(),
                                                  forward=self.forward.get())
        self.active_kind = kind
        for widget in self.options.winfo_children():
            widget.destroy()
        saved = self.drafts.get(kind, self.settings.get(kind, {}))
        for box, value in zip(self.texts, saved.get("texts", DEFAULTS[kind])):
            fill_text(box, value)
        self.title_var.set(saved.get("title", f"{date.today():%m/%d} {kind}"))
        self.forward.set(saved.get("forward", False))
        if kind == EXAM:
            self.before.set(saved.get("evening", "22:15"))
            self.after.set(saved.get("morning", "10:15"))
            field(self.options, "기본 시험일", self.day)
            field(self.options, "전날 응원", self.before, 8)
            field(self.options, "당일 요청", self.after, 8)
            hint = "학생 한 명당 한 줄입니다. 두 번째 열에 시험일을 넣으면 기본 시험일보다 우선합니다. 문구에 {학생}, {시험일}을 쓸 수 있습니다."
        else:
            ttk.Checkbutton(self.options, text="보호자 미등록 시 학생에게 전달 부탁 문구 추가", variable=self.forward).pack(side="left")
            hint = "같은 보호자는 한 건으로 합칩니다. 세 번째 열에 학생, 직접 또는 이번에만 쓸 대화명을 넣을 수 있습니다."
            hint += " 두 번째 열에 청구액을 넣으세요. 문구에 {학생}, {금액}을 쓸 수 있습니다." if kind == BILL else " 두 번째 열은 비워 두세요."
        self.hint.configure(text=hint)
        self.labels[0].configure(text={EXAM:"시험 전날", BILL:"청구 안내", NOTICE:"공지 본문"}[kind])
        self.labels[1].configure(text="시험 당일" if kind == EXAM else "입금 확인 후 감사 답장")
        for widget in (self.texts[1], self.labels[1]):
            if kind == NOTICE:
                widget.grid_remove()
            else:
                widget.grid()
        self.texts[0].grid_configure(rowspan=3 if kind == NOTICE else 1)

    def messages(self):
        return [box.get("1.0", "end-1c") for box in self.texts]

    def save_template(self):
        updated = dict(self.settings)
        updated[self.kind.get()] = {"texts":self.messages(), "evening":self.before.get(), "morning":self.after.get()}
        self.store.save_settings("templates", updated, self.settings)
        self.settings = updated
        messagebox.showinfo("템플릿", "이 계정의 문구와 시간 설정을 저장했습니다.", parent=self)

    def create(self):
        plan = create_plan(self.kind.get(), self.title_var.get(), self.roster.get("1.0", "end-1c"),
                           self.messages(), {k:Contact(**v) for k,v in self.contacts.items()},
                           self.app.direct_mappings, exam_day=self.day.get(), evening=self.before.get(),
                           morning=self.after.get(), forward=self.forward.get())
        signature = plan.signature()
        prior = next((old for old in self.store.plans() if old.signature() == signature), None)
        if prior and not messagebox.askyesno("같은 업무가 있습니다.",
                f"‘{prior.title}’의 대상·내용·시각이 같습니다. 새 업무로 만들면 다시 보낼 수 있습니다.\n"
                "새 업무를 만들까요? ‘아니요’를 누르면 기존 업무를 엽니다.", default="no", parent=self):
            plan = prior
        else:
            self.store.save(plan)
        self.query.set("")
        self.filter.set("전체")
        self.reload(plan.key)
        self.book.select(0)
