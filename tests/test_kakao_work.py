"""Synthetic, offline cases for the account-scoped work board and both handoff directions."""
from dataclasses import replace
from datetime import datetime
import json
import os
from unittest.mock import Mock, patch

import pytest

from kakao_gui_work import WorkBoard, fill_text
from kakao_run_journal import RunJournal
from kakao_send_service import SendRunRequest
from kakao_work import (BILL, DEFAULTS, EXAM, FOLLOWUP, FORWARD, NOTICE, STUDENT_THANKS,
                        Contact, WorkError, WorkStore, contact_suggestions, create_plan, digest)
from kakao_sender import MessageRow
from test_kakao_gui_layout import isolated_gui_fixture
from test_kakao_hub_recovery import fake_app

ROOMS = {"a 학생가": "101", "a 학생나": "102", "b 보호자": "201", "b 다른방": "202"}
CONTACTS = {name: Contact(name, "B 보호자", "입금자", "201") for name in ("a 학생가", "a 학생나")}
NOW = datetime(2031, 1, 1, 13, 20)


def plan_for(kind, roster, **options):
    templates = ("공지 {학생}", "") if kind == NOTICE else DEFAULTS[kind]
    return create_plan(kind, "가상 업무", roster, templates, CONTACTS, ROOMS, now=NOW, **options)


def test_one_family_one_bill_and_distinct_steps():
    plan = plan_for(BILL, "A 학생가\t15,000원\nA 학생나\t7500")
    task, = plan.tasks
    assert task.payer == "입금자" and task.room == "201" and task.amount == 22500
    assert "22,500원" in plan.preview({0})[0].text
    task.steps[0].status = "direct_sent"
    assert task.action(BILL) == "입금 확인"
    assert not plan.preview({0})
    task.paid = True
    assert plan.preview({0})[0].text == DEFAULTS[BILL][1]
    task.steps[1].status = "sent"
    assert plan.remaining() == 0
    assert not plan.preview({0})


def test_student_exception_manual_routing_and_missing_parent():
    plan = plan_for(BILL, "A 학생가\t15000\t학생\nA 학생나\t7500\t직접\n미등록\t1000")
    student, manual, missing = plan.tasks
    assert student.steps[0].text.startswith(FORWARD)
    assert manual.action(BILL) == "직접 처리" and missing.action(BILL) == "연락처 확인"
    assert len(plan.preview({0, 1, 2})) == 1
    student.paid = True
    assert plan.preview({0})[0].text == STUDENT_THANKS
    plan.assign(2, "B 다른방", ROOMS)
    with pytest.raises(WorkError, match="섞여"):
        plan.preview({0, 2})
    with pytest.raises(WorkError, match="같은 방"):
        plan.assign(1, "B 다른방", ROOMS)
    plan.assign(1, "", ROOMS, student=True)
    assert plan.tasks[1].target == "A 학생나" and plan.tasks[1].steps[0].text.startswith(FORWARD)
    assert CONTACTS["a 학생나"].guardian_id == "201"


def test_exam_day_and_order_allow_multiple_dates_without_duplicates():
    plan = plan_for(EXAM, "A 학생가\t2031-01-06\nA 학생나\nA 학생가\t2031-01-07", exam_day="2031-01-04")
    rows = plan.preview({0, 1, 2})
    assert len(rows) == 6 and len({r.row_number for r in rows}) == 6
    assert rows[0].scheduled_at == datetime(2031, 1, 3, 22, 15)
    assert rows[1].scheduled_at == datetime(2031, 1, 4, 10, 15)
    assert rows[0].chat_name == "A 학생나"
    for step in plan.tasks[0].steps:
        step.status = "schedule_acknowledged"
    assert plan.tasks[0].action(EXAM) == "시험지 회수"
    assert not plan.preview({0})
    with pytest.raises(WorkError):
        plan_for(EXAM, "A 학생가\t2031-01-06\na  학생가\t20310106")
    with pytest.raises(ValueError, match="5분"):
        plan_for(EXAM, "A 학생가", exam_day="2031-01-04", evening="21:02")
    with pytest.raises(WorkError):
        plan.validate_selection([(0, replace(rows[0], scheduled_at=None))], ROOMS)


def test_reject_wrong_recipient_changed_mapping_and_duplicate_row():
    plan = plan_for(NOTICE, "A 학생가\nA 학생나")
    row, = plan.preview({0})
    with pytest.raises(WorkError, match="방 ID"):
        plan.validate_selection([(0, row)], {**ROOMS, "b 보호자": "202"})
    with pytest.raises(WorkError):
        plan.validate_selection([(0, row), (1, row)], ROOMS)
    with pytest.raises(WorkError):
        plan.validate_selection([(0, replace(row, chat_name="B 다른방"))], ROOMS)
    with pytest.raises(WorkError):
        plan.assign(0, "", ROOMS, student=True)
    with pytest.raises(WorkError):
        plan_for(NOTICE, "A 학생가\t직접")
    with pytest.raises(WorkError):
        plan_for(BILL, "A 학생가\t15000\t없는 방")


@pytest.fixture
def store(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows DPAPI")
    return WorkStore("111", tmp_path / "work")


def test_optimistic_revision_encryption_and_account_isolation(store, tmp_path):
    plan = plan_for(NOTICE, "A 학생가")
    store.save(plan)
    stale = store.get_plan(plan.key)
    plan.tasks[0].done = True
    store.save(plan)
    with pytest.raises(WorkError):
        store.save(stale)
    assert store.get_plan(plan.key).remaining() == 0
    assert not WorkStore("112", tmp_path / "work").plans()
    assert "가상 업무".encode() not in (store.folder / "work.sqlite3").read_bytes()


def test_spoiler_explicit_task_import_is_private_manual_idempotent_and_retryable(store):
    import win32crypt
    folder = store.folder / "inbox"
    folder.mkdir()
    event = dict(account_id="111", chat_id="201", log_id="33", text="요청\n본문",
                 title="합성 질문", time="2031-01-01T12:00:00+09:00")
    path = folder / (digest("201/33") + ".task")

    def write(account):
        data = json.dumps(dict(event, account_id=account), ensure_ascii=False).encode()
        path.write_bytes(win32crypt.CryptProtectData(data, None, b"HDHkakao.Task.v1", None, None, 0))

    path.write_bytes(b"bad data")
    assert store.import_spoiler() == 1 and path.exists()
    write("112")
    assert store.import_spoiler() == 1 and path.exists()
    for _ in range(2):
        write("111")
        assert store.import_spoiler() == 0 and not path.exists()
    plan, = store.plans()
    assert plan.kind == FOLLOWUP and len(plan.tasks) == 1
    assert "요청\n본문" in plan.tasks[0].note
    assert plan.preview({0}) == []
    plan.tasks[0].done = True
    store.save(plan)
    store.remove_done(plan)
    assert not store.plans()
    write("111")
    assert store.import_spoiler() == 0 and len(store.plans()) == 1


def test_crash_recovery_and_file_options_do_not_resend_ambiguous_rows(store, tmp_path):
    journal = RunJournal(tmp_path / "synthetic.sqlite3")
    plan = plan_for(EXAM, "A 학생가\nA 학생나", exam_day="2031-01-04")
    store.save(plan)
    selected = tuple(enumerate(plan.preview({0, 1})))
    run = journal.begin_run("crash", selected)
    store.bind_run(plan.key, "crash", selected, ROOMS)
    assert not store.get_plan(plan.key).preview({0, 1})
    run.mark_attempt(0, "scheduled")
    run.add_result({"row_index": 1, "status": "scheduled"})
    run.add_result({"row_index": 2, "status": "error", "partial": True, "retry_transport": "macro"})
    run.finish("failed")
    loaded = store.get_plan(plan.key)
    store.reconcile(loaded, journal)
    assert [r.row_number for r in loaded.preview({0, 1})] == [selected[3][1].row_number]
    assert loaded.tasks[0].action(EXAM) == "결과 확인"
    other = plan_for(NOTICE, "A 학생가")
    store.save(other)
    row = replace(other.preview({0})[0], attachments=(tmp_path / "example.pdf",), image_bundle=False)
    run = journal.begin_run("files", ((3, row),))
    store.bind_run(other.key, "files", [(3, row)], ROOMS)
    run.finish("cancelled")
    loaded = store.get_plan(other.key)
    store.reconcile(loaded, journal)
    assert loaded.preview({0}) == [row]


def test_linked_worker_writes_receipt_before_completion_and_rejects_repeat(store, tmp_path):
    app = fake_app()
    app.run_journal = RunJournal(tmp_path / "test.db")
    plan = plan_for(NOTICE, "A 학생가")
    store.save(plan)
    request = SendRunRequest(selected=tuple(enumerate(plan.preview({0}))), config={}, countdown=0,
        delay_scale=1, common_schedule=None, continue_on_error=True, confirm_each=False,
        direct_enabled=True, work_plan_id=plan.key, chat_mappings=tuple(ROOMS.items()))

    def transport(_request, context):
        assert store.get_plan(plan.key).tasks[0].action(NOTICE) == "실행 중"
        context.mark_attempt(0, "direct")
        context.add_result({"row_index": 0, "status": "direct_sent"})

    app._send_worker_impl = Mock(side_effect=transport)
    with patch("kakao_sender_gui.current_account", return_value=store.account), patch(
            "kakao_sender_gui.WorkStore", return_value=store):
        result = app.send_worker(request)
        assert not result.failure
        assert app.run_journal.load_recovery(str(result.run_id)).metadata["work_plan_id"] == plan.key
        assert store.get_plan(plan.key).remaining() == 0
        assert app.send_worker(request).failure
        app._send_worker_impl.assert_called_once()


def test_partial_confirmation_leaves_unmatched_recipient_in_work_plan(store, tmp_path):
    app = fake_app()
    app.run_journal = RunJournal(tmp_path / "partial.db")
    plan = plan_for(NOTICE, "A 학생가\nA 학생나\t\tB 다른방")
    store.save(plan)
    request = SendRunRequest(selected=tuple(enumerate(plan.preview({0, 1}))), config={}, countdown=0,
        delay_scale=1, common_schedule=None, continue_on_error=True, confirm_each=False,
        direct_enabled=True, work_plan_id=plan.key, chat_mappings=(("b 보호자", "201"),),
        blocked_direct_names=("B 다른방",))

    def transport(_request, context):
        context.mark_attempt(0, "direct")
        context.add_result({"row_index": 0, "status": "direct_sent"})
        context.add_result({"row_index": 1, "status": "error", "failure_stage": "mapping"})

    app._send_worker_impl = transport
    with patch("kakao_sender_gui.current_account", return_value=store.account), patch(
            "kakao_sender_gui.WorkStore", return_value=store):
        assert not app.send_worker(request).failure
    retained = store.get_plan(plan.key)
    assert [row.chat_name for row in retained.preview({0, 1})] == ["B 다른방"]
    assert retained.tasks[1].room == "202" and not retained.tasks[1].steps[0].run


@pytest.fixture(scope="module")
def gui():
    # Reuse the Tk interpreter on Windows, as in the layout tests.
    with isolated_gui_fixture() as fixture:
        yield fixture


@pytest.fixture
def board_fixture(gui, store):
    app = gui.app
    app.rows = []
    app.direct_mappings = ROOMS
    app.direct_enabled_var.set(False)
    app._work_plan_id = ""
    with patch("kakao_gui_work.current_account", return_value=store.account):
        yield gui
    assert not gui.blocked


def test_payment_mark_preserves_only_selected_recipients(store, board_fixture):
    store.save(plan_for(BILL, "A 학생가\t25000\nA 학생나\t10000\t학생"))
    app = board_fixture.app
    board = WorkBoard(app, store)
    board.withdraw()
    board.tasks.selection_set("0")
    board.change("paid")
    assert board.tasks.selection() == ("0",)
    assert "10,000원" in board.summary.cget("text")
    board.open_preview()
    assert [r.text for r in app.rows] == [DEFAULTS[BILL][1]]


def test_contact_candidates_are_exact_distinct_and_never_replace_saved_links():
    rows = [MessageRow(2, "A 가상1 학생라", "예시")]
    mappings = {
        "a 가상1 학생가": "100", "B 가상1 학생가 어머님": "200",
        "a 가상2 학생가": "101", "a 가상1 학생나": "102", "b 가상1 학생나 어머님": "102",
        "a 가상1 학생다": "103", "b 가상1 학생다 어머님": "invalid",
        "b 가상1 학생라 어머님": "204", "B 가상2 학생마 어머님": "205",
    }
    candidates = contact_suggestions(mappings, {}, rows)
    assert len(candidates) == 5
    assert candidates["a 가상1 학생가"].guardian_id == "200"
    assert candidates["a 가상1 학생라"].guardian_id == "204"
    assert not any(candidates[k].guardian for k in ("a 가상2 학생가", "a 가상1 학생나", "a 가상1 학생다"))
    assert "a 가상1 학생가" not in contact_suggestions(mappings, {"a 가상1 학생가": {}})
    conflict = {**mappings, "b  가상1 학생가 어머님": "206"}
    assert not contact_suggestions(conflict, {})["a 가상1 학생가"].guardian_id


def test_saved_room_candidates_visible_without_csv_and_persist_only_on_review(store, board_fixture):
    app = board_fixture.app
    initial = {"a 가상1 학생가": "101", "b 가상1 학생가 어머님": "201",
               "a 가상1 학생나": "102", "b 가상1 학생나 어머님": "202", "a 가상2 학생가": "103"}
    app.direct_mappings = dict(initial)
    board = WorkBoard(app, store, 1)
    board.withdraw()
    try:
        assert not app.rows and len(board.people.get_children()) == 3
        assert "연결 후보 2건" in board.contact_summary.cget("text")
        assert board.contacts == {} and store.get("contacts") is None
        board.contact_query.set("학생나")
        board.select_suggestions()
        assert board.people.selection() == ("a 가상1 학생나",)
        with patch("kakao_gui_work.messagebox.askyesno", return_value=False):
            board.save_suggestions()
        assert store.get("contacts") is None
        with patch("kakao_gui_work.messagebox.askyesno", return_value=True):
            app.direct_mappings["b 가상1 학생나 어머님"] = "302"
            with pytest.raises(WorkError, match="방 ID"):
                board.save_suggestions()
            assert store.get("contacts") is None
            app.direct_mappings = dict(initial)
            board.save_suggestions()
            assert set(store.get("contacts")) == {"a 가상1 학생나"}
            assert store.get("contacts")["a 가상1 학생나"]["guardian_id"] == "202"
            board.contact_query.set("")
            board.select_suggestions()
            assert board.people.selection() == ("a 가상1 학생가",)
            board.people.selection_set("a 가상1 학생나")
            board.remove_contacts()
            assert store.get("contacts") == {} and len(board.people.get_children()) == 3
        assert app.direct_mappings == initial
    finally:
        board.destroy()


def test_real_widgets_preserve_test_limit_and_unsaved_template(store, board_fixture):
    app = board_fixture.app
    app.limit_var.set(2)
    app.test_one_var.set(True)
    board = WorkBoard(app, store)
    board.withdraw()
    fill_text(board.roster, "A 학생가\nA 학생나")
    fill_text(board.texts[0], "가상 응원")
    board.kind.set(NOTICE)
    board.kind.set(EXAM)
    assert board.messages()[0] == "가상 응원"
    board.create()
    with patch("kakao_gui_work.messagebox.askyesno", return_value=False) as prompt:
        board.create()
        prompt.assert_called_once()
    assert len(store.plans()) == 1
    key = board.current_plan().key
    board.open_preview()
    assert app._work_plan_id == key and app.file_path is None
    app.add_preview_row()
    app.duplicate_selected_rows()
    assert len(app.rows) == 4 and app.rows[0].text == "가상 응원"
    assert app.test_one_var.get() and app.limit_var.get() == 2
