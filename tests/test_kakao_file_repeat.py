"""Synthetic document reloads exercise the same journal and UI recovery routes."""
from concurrent.futures import Future
from dataclasses import replace
from unittest.mock import Mock, patch

from kakao_document import load_document
from kakao_gui_loading import RepeatDocument, check_document_history
from kakao_run_journal import RunJournal
from test_kakao_gui_responsive_loading import LoadingHost
from test_kakao_hub_recovery import Var, fake_app


def interrupted_file(tmp_path):
    journal = RunJournal(tmp_path / "history" / "runs.db")
    filename = tmp_path / "renamed.csv"
    filename.write_text("chat_name,text\na,one\nb,two\nc,three\nd,four\ne,five\n", encoding="utf-8-sig")
    document = load_document(filename)
    prior = journal.begin_run("prior", tuple(enumerate(document.rows)), "other.csv")
    prior.add_result({"row_index": 0, "status": "direct_sent"})
    prior.mark_attempt(1, "direct")
    prior.add_result({"row_index": 2, "status": "stopped"})
    prior.add_result({"row_index": 3, "status": "error", "retry_transport": "macro"})
    prior.finish("failed")
    return journal, document


def test_repeat_offers_only_unattempted_or_explicit_retry_rows(tmp_path):
    journal, document = interrupted_file(tmp_path)
    repeat = check_document_history(document, journal)
    assert isinstance(repeat, RepeatDocument)
    assert repeat.previous.results[1]["status"] == "unknown"
    for action, expected in (("remaining", ["c", "e"]), ("retry", ["d"])):
        app = fake_app()
        app.start_at_var = Var(9)
        app.refresh_primary_action_visual = Mock()
        with patch("kakao_gui_loading.choose_repeat_action", return_value=action):
            app.review_file_document(repeat)
        assert [row.chat_name for row in app.rows] == expected
        assert app.file_path == document.source_path
        assert app._restored_retry_only == (action == "retry")
        assert app.start_at_var.get() == 1
        assert all(parent == "prior" for parent, _ in app._recovery_sources_by_number.values())
        app.start_sending.assert_not_called()


def test_cancel_preserves_active_document_and_new_explicitly_loads_all(tmp_path):
    journal, document = interrupted_file(tmp_path)
    repeat = check_document_history(document, journal)
    app = fake_app()
    app.apply_loaded_document = Mock()
    with patch("kakao_gui_loading.choose_repeat_action", side_effect=["cancel", "new"]):
        app.review_file_document(repeat)
        app.apply_loaded_document.assert_not_called()
        app.review_file_document(repeat)
    app.apply_loaded_document.assert_called_once_with(document)
    app.start_sending.assert_not_called()


def test_first_file_waits_for_journal_without_blocking_owner(tmp_path):
    journal, document = interrupted_file(tmp_path)
    host = LoadingHost(load_document)
    host._journal_loading = True
    host._journal_future = Future()
    assert host.request_document_load(document.source_path)
    assert not host.documents
    host._journal_future.set_result(journal)
    result = host.take_result("document_load_result")
    assert isinstance(result[1], RepeatDocument)
    host.cancel_document_load()
    with patch("kakao_gui_loading.choose_repeat_action") as choose:
        host.handle_document_load_result(result)
        choose.assert_not_called()


def test_changed_content_is_new_and_an_active_copy_blocks(tmp_path):
    journal, document = interrupted_file(tmp_path)
    changed = replace(document, rows=(replace(document.rows[0], text="other"), *document.rows[1:]))
    assert check_document_history(changed, journal) is changed
    journal.begin_run("current", tuple(enumerate(document.rows)), "other.csv")
    app = fake_app()
    app.apply_loaded_document = Mock()
    with patch("kakao_gui_loading.messagebox.showwarning") as warn:
        app.review_file_document(check_document_history(document, journal))
        warn.assert_called_once()
    app.apply_loaded_document.assert_not_called()
