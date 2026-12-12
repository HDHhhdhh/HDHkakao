"""Shared, Tk-independent gates for the file, matching and send commands."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from kakao_mapping_policy import normalize_chat_match_name
from kakao_sender import MessageRow


@dataclass(frozen=True, slots=True)
class ManualSendScope:
    """The original selection stays fixed while the operator resolves names."""

    token: object | None
    rows: tuple[MessageRow, ...]
    direct_names: tuple[str, ...]

    def remaining_count(self, unresolved: Sequence[str]) -> int:
        blocked = {normalize_chat_match_name(name) for name in unresolved}
        # This chooser is entered only when there is no common schedule.
        # Scheduled rows remain eligible even if the same name has no direct ID.
        return sum(row.scheduled_at is not None or normalize_chat_match_name(row.chat_name) not in blocked
                   for row in self.rows)


def operation_block(state: Mapping[str, Any]) -> str:
    if state.get("_close_requested"):
        return "종료 중"
    worker = state.get("worker")
    if state.get("active_run") is not None or (worker is not None and worker.is_alive()):
        return "실행 중"
    if (state.get("_auto_match_waiting_to_send") or state.get("_send_preflight_active")
            or state.get("_active_send_preparation_token") is not None):
        return "발송 확인 중"
    return ""


def action_block_reason(state: Mapping[str, Any], action: str, selected: Sequence,
                        direct_names: Callable[[Sequence], Sequence[str]]) -> str:
    blocked = operation_block(state)
    if blocked or action == "open":
        return blocked
    if action == "diagnostics":
        return "대상 확인 중" if state.get("_auto_match_loading") else ""
    if state.get("_document_loading"):
        return "파일 읽는 중"
    if action in {"mode", "edit"}:
        return ""
    if action in {"mapping", "register"}:
        if state.get("_auto_match_loading") or state.get("_diagnostic_busy"):
            return "채팅방 확인 중"
        if action == "mapping" and not state.get("rows"):
            return "발송 목록 필요"
        return ""
    if state.get("_journal_loading"):
        return "실행 기록 준비 중"
    if state.get("_journal_error"):
        return "실행 기록 확인 필요"
    if action == "retry":
        return "" if selected else "2차 전송 대상 없음"
    if state.get("_restored_retry_only"):
        return "2차 전송 대상"
    if not selected:
        return "발송 대상 없음"
    for flag, reason in (("_diagnostic_busy", "연결 점검 중"), ("_auto_match_loading", "대상 확인 중"),
                         ("_file_match_failed", "자동 매칭 다시 실행")):
        if state.get(flag):
            return reason if direct_names(selected) else ""
    return ""
