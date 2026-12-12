"""Account-scoped work plans. Planning and follow-up never invoke a transport."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from kakao_app_paths import local_data_dir
from kakao_direct import CredentialVault, CredentialVaultError
from kakao_gui_constants import CLEARABLE_RESULT_STATUSES
from kakao_mapping_policy import normalize_chat_match_name, positive_numeric_chat_id, resolve_chat_mapping
from kakao_sender import MessageRow, validate_schedule_row

EXAM = "시험 응원·시험지 회수"
BILL = "교재비 청구·입금 확인"
NOTICE = "보호자 공지"
FOLLOWUP = "Spoiler 답장"
THANKS = "입금 감사"
DEFAULTS = {
    EXAM: ("📢 시험 잘 보고 오세요!\n\n오늘은 일찍 자고, 지금까지의 노력을 믿고 시험에 집중하세요. 화이팅!",
           "📢 시험지 보내주세요.\n\n시험 보느라 수고하셨습니다! 시험지 앞뒤를 빠짐없이 찍어서 보내주세요."),
    BILL: ("안녕하세요. {학생} 교재비 {금액}원 입금 부탁드립니다. 감사합니다.",
           "안녕하세요. 교재비 입금을 확인했습니다. 감사합니다."),
    NOTICE: ("", ""),
}
FORWARD = "보호자께 아래 내용을 전달해 주세요.\n"
STUDENT_THANKS = "교재비 입금을 확인했습니다. 보호자께 감사 인사도 함께 전해 주세요."
DONE = CLEARABLE_RESULT_STATUSES
RETRYABLE = {"", "error", "skipped", "stopped"}


class WorkError(ValueError):
    pass


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass
class Contact:
    student: str
    guardian: str = ""
    payer: str = ""
    guardian_id: str = ""


@dataclass(frozen=True)
class ContactSuggestion:
    """Read-only PC alias hint. Only a reviewed Contact may route a message."""
    student: str
    student_id: str
    guardian: str = ""
    guardian_id: str = ""


def contact_suggestions(mappings, contacts, rows=()):
    """Match the complete alias, including school and class. Never infer by surname."""
    rooms = {}
    students = {}
    for alias, value in mappings.items():
        key = normalize_chat_match_name(alias)
        room = positive_numeric_chat_id(value)
        # Conflicting or invalid normalized entries cannot support a suggestion.
        rooms[key] = room if rooms.get(key, room) == room else ""
        if key.startswith("a "):
            students[key] = "A " + " ".join(alias.split())[2:]
    # Also support CSV students whose own room isn't registered yet.
    for row in rows:
        key = normalize_chat_match_name(row.chat_name)
        if key.startswith("a "):
            students[key] = row.chat_name.strip()
    suggestions = {}
    for key, name in students.items():
        if key in contacts or (key in rooms and not rooms[key]):
            continue
        student_id = rooms.get(key, "")
        guardian = "B " + " ".join(name.split())[2:] + " 어머님"
        guardian_id = rooms.get("b " + key[2:] + " 어머님", "")
        if guardian_id and guardian_id != student_id:
            suggestions[key] = ContactSuggestion(name, student_id, guardian, guardian_id)
        else:
            suggestions[key] = ContactSuggestion(name, student_id)
    return suggestions


@dataclass
class Step:
    number: int
    label: str
    text: str
    due: str = ""
    status: str = ""
    run: str = ""
    index: int = -1
    attachments: list[str] = field(default_factory=list)
    image_bundle: bool = True

    def row(self, target: str) -> MessageRow:
        due = datetime.fromisoformat(self.due) if self.due else None
        return MessageRow(self.number, target, self.text, tuple(Path(p) for p in self.attachments),
                          self.image_bundle, scheduled_at=due)


@dataclass
class Task:
    students: str
    target: str
    room: str
    steps: list[Step] = field(default_factory=list)
    payer: str = ""
    amount: int = 0
    paid: bool = False
    manual: bool = False
    done: bool = False
    note: str = ""
    via_student: bool = False
    import_key: str = ""

    def action(self, kind):
        if self.done:
            return "완료"
        if self.manual:
            return "직접 처리"
        if not self.target:
            return "연락처 확인"
        if any(s.status == "running" for s in self.steps):
            return "실행 중"
        if any(s.status == "unknown" for s in self.steps):
            return "결과 확인"
        for step in self.steps:
            if step.label == THANKS and not self.paid:
                return "입금 확인"
            if kind == BILL and self.paid and step.label != THANKS:
                continue
            if step.status not in DONE:
                return step.label + (" 재시도" if step.status == "error" else " 대기")
        return "시험지 회수" if kind == EXAM else "완료"

    def ready(self, kind):
        if self.done or self.manual or not self.target:
            return []
        return [s for s in self.steps if s.status in RETRYABLE
                and (kind != BILL or (s.label == THANKS) == self.paid)]


@dataclass
class Plan:
    title: str
    kind: str
    tasks: list[Task]
    key: str = field(default_factory=lambda: uuid.uuid4().hex)
    revision: int = 0

    def remaining(self):
        return sum(t.action(self.kind) != "완료" for t in self.tasks)

    def preview(self, indexes):
        if self.kind == BILL and len({t.paid for i, t in enumerate(self.tasks)
                                     if i in indexes and t.ready(self.kind)}) > 1:
            raise WorkError("청구와 감사 답장이 섞여 있습니다. 한 종류만 선택하세요.")
        rows = [s.row(task.target) for i, task in enumerate(self.tasks) if i in indexes
                for s in task.ready(self.kind)]
        return sorted(rows, key=lambda r: (r.scheduled_at or datetime.min, r.row_number))

    def signature(self):
        return self.kind, sorted((normalize_chat_match_name(t.students), normalize_chat_match_name(t.target),
                                  t.amount, tuple((s.text, s.due) for s in t.steps)) for t in self.tasks)

    def assign(self, index, target, mappings, *, student=False):
        task = self.tasks[index]
        if self.kind not in (BILL, NOTICE) or task.done or any(s.run for s in task.steps):
            raise WorkError("아직 발송을 실행하지 않은 청구나 공지만 대상을 바꿀 수 있습니다.")
        if student:
            if ", " in task.students:
                raise WorkError("여러 학생의 합산 내역은 학생 한 명에게 보낼 수 없습니다.")
            target = task.students
        room = resolve_chat_mapping(mappings, target)
        if not room:
            raise WorkError("저장된 대화명을 선택하세요.")
        if not student and any(resolve_chat_mapping(mappings, name) == room for name in task.students.split(", ")):
            raise WorkError("학생에게 전달하려면 학생 경유를 선택하세요.")
        if any(t is not task and t.room == room for t in self.tasks):
            raise WorkError("이미 같은 방이 있습니다. 보호자 관계를 저장하고 합산 명단을 새로 만드세요.")
        if task.via_student and not student:
            raise WorkError("학생 전달용 문구입니다. 보호자 관계를 저장하고 명단을 새로 만드세요.")
        if student and not task.via_student:
            task.steps[0].text = FORWARD + task.steps[0].text
            if self.kind == BILL:
                task.steps[1].text = STUDENT_THANKS
        task.target, task.room, task.manual, task.via_student = target, room, False, student

    def validate_selection(self, rows, mappings):
        available = {step.number: (task, step) for task in self.tasks for step in task.ready(self.kind)}
        for _, row in rows:
            pair = available.pop(row.row_number, None)
            if not pair or row.chat_name != pair[0].target:
                raise WorkError("대상이나 처리 상태가 바뀌었습니다. 업무에서 남은 명단을 다시 여세요.")
            task, step = pair
            if task.room and resolve_chat_mapping(mappings, task.target) != task.room:
                raise WorkError("저장된 방 ID가 달라졌습니다. 업무에서 연락처를 다시 확인하세요.")
            if step.due and not row.scheduled_at:
                raise WorkError("시험 예약 시각이 비어 있습니다. 예약일시를 확인하세요.")


def render(text, students, amount, exam_day):
    result = text.replace("{학생}", students).replace("{금액}", f"{amount:,}").replace("{시험일}", exam_day)
    if not result.strip():
        raise WorkError("메시지 내용을 입력하세요.")
    return result


def create_plan(kind, title, roster, templates, contacts, mappings, *, exam_day="", evening="22:15",
                morning="10:15", forward=False, now=None):
    """Roster columns: exact student alias, optional date/amount, one-off route."""
    if not title.strip() or kind not in DEFAULTS:
        raise WorkError("업무 이름과 유형을 확인하세요.")
    first, second = templates
    if kind == BILL and "{금액}" not in first:
        raise WorkError("청구 문구에 {금액}을 넣으세요.")
    groups = {}
    seen = set()
    for number, line in enumerate(roster.splitlines(), 1):
        if not line.strip():
            continue
        cells = [x.strip() for x in line.split("\t")]
        if len(cells) > 3 or not cells[0]:
            raise WorkError(f"{number}행의 열을 확인하세요.")
        student, value, override = (cells + ["", ""])[:3]
        name = normalize_chat_match_name(student)
        if kind == NOTICE and value:
            raise WorkError(f"{number}행의 두 번째 열은 비워 두세요. 이번 수신자는 세 번째 열에 넣으세요.")
        day = (value or exam_day) if kind == EXAM else ""
        if kind == EXAM:
            try:
                day = date.fromisoformat(day).isoformat()
            except ValueError:
                raise WorkError(f"{number}행의 시험일을 YYYY-MM-DD 형식으로 입력하세요.") from None
        if (name, day) in seen:
            raise WorkError(f"{number}행에 같은 대상과 일정이 두 번 있습니다.")
        seen.add((name, day))
        contact = contacts.get(name, Contact(student))
        amount = 0
        if kind == BILL:
            value = value.replace(",", "").removesuffix("원").strip()
            if not value.isdecimal() or len(value) > 10 or int(value) <= 0:
                raise WorkError(f"{number}행의 두 번째 열에 청구액을 원 단위로 입력하세요.")
            amount = int(value)
        if kind == EXAM and override not in ("", "학생", "직접"):
            raise WorkError(f"{number}행의 시험 안내는 학생에게만 보낼 수 있습니다.")
        manual = override == "직접"
        target = student if kind == EXAM or override == "학생" else override or contact.guardian
        via_student = kind != EXAM and (normalize_chat_match_name(target) == name or (not target and forward))
        if via_student:
            target = student
        if manual:
            target = ""
        room = resolve_chat_mapping(mappings, target) if target else ""
        if override and not manual and target != student and not room:
            raise WorkError(f"{number}행의 이번 수신자와 연결된 ID가 없습니다. 연락처 등록을 먼저 해 주세요.")
        if target and target != student and not manual:
            if not room or (not override and room != contact.guardian_id):
                target, room = "", ""
        # Combine only explicitly linked, verified same-guardian recipients.
        key = ("family", room) if room and not via_student and kind != EXAM else ("row", number)
        if key not in groups:
            groups[key] = (Task(student, target, room or "", payer=contact.payer,
                                manual=manual, via_student=via_student), day, via_student)
        else:
            task = groups[key][0]
            task.students += ", " + student
            if contact.payer and contact.payer not in task.payer.split(", "):
                task.payer = ", ".join(filter(None, (task.payer, contact.payer)))
        groups[key][0].amount += amount
    if not groups:
        raise WorkError("학생 대화명을 한 줄에 한 명씩 입력하세요.")
    tasks = []
    for task, day, via_student in groups.values():
        number = 2 + len(tasks) * 2
        text = render(first, task.students, task.amount, day)
        if kind == EXAM:
            try:
                exam = date.fromisoformat(day)
                before = datetime.combine(exam - timedelta(days=1), time.fromisoformat(evening))
                after = datetime.combine(exam, time.fromisoformat(morning))
                if before.tzinfo or after.tzinfo:
                    raise ValueError
            except (ValueError, OverflowError):
                raise WorkError("시험일은 YYYY-MM-DD, 시각은 HH:MM 형식으로 입력하세요.") from None
            task.steps = [Step(number, "시험 응원", text, before.isoformat()),
                          Step(number + 1, "시험지 요청", render(second, task.students, 0, day), after.isoformat())]
            for step in task.steps:
                row = step.row(task.students)
                validate_schedule_row(row, row.scheduled_at, now=now)
        else:
            task.steps = [Step(number, "청구" if kind == BILL else "공지", (FORWARD if via_student else "") + text)]
            if kind == BILL:
                reply = STUDENT_THANKS if via_student else render(second, task.students, task.amount, "")
                task.steps.append(Step(number + 1, THANKS, reply))
        tasks.append(task)
    return Plan(title.strip(), kind, tasks)


def current_account(vault=None):
    try:
        data = CredentialVault(vault).load() or {}
    except CredentialVaultError:
        raise WorkError("태블릿 계정을 확인할 수 없습니다. 연결 점검에서 인증을 확인하세요.") from None
    account = str(data.get("user_id") or data.get("userId") or "").strip()
    if not account or not account.isdecimal():
        raise WorkError("Spoiler에서 태블릿 계정을 연결한 뒤 업무를 여세요.")
    return account


def unprotect(data, entropy):
    import win32crypt
    import pywintypes
    try:
        return win32crypt.CryptUnprotectData(data, entropy, None, None, 0)[-1]
    except pywintypes.error:
        raise WorkError("업무 기록을 열지 못했습니다. 저장한 Windows 계정을 확인하세요.") from None


class WorkStore:
    """One encrypted document per plan. A revision check prevents lost updates."""
    def __init__(self, account, root=None):
        self.account = account
        self.folder = (root or local_data_dir() / "work") / digest(account)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.entropy = b"HDHkakao.Work.v1/" + digest(account).encode()
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS docs (key TEXT PRIMARY KEY, revision INTEGER, body BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS imports (key TEXT PRIMARY KEY)")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.folder / "work.sqlite3", timeout=2)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def encode(self, data):
        import win32crypt
        import pywintypes
        raw = json.dumps(data, ensure_ascii=False).encode()
        try:
            return win32crypt.CryptProtectData(raw, None, self.entropy, None, None, 0)
        except pywintypes.error:
            raise WorkError("업무 기록을 암호화하지 못했습니다.") from None

    def decode(self, blob):
        return json.loads(unprotect(blob, self.entropy))

    def get(self, key, default=None):
        with self.transaction() as db:
            row = db.execute("SELECT body FROM docs WHERE key=?", (key,)).fetchone()
            return self.decode(row[0]) if row else default

    def save(self, plan):
        data = asdict(plan)
        data["revision"] += 1
        with self.transaction() as db:
            if plan.revision:
                updated = db.execute("UPDATE docs SET body=?,revision=revision+1 WHERE key=? AND revision=?",
                                     (self.encode(data), plan.key, plan.revision))
                if not updated.rowcount:
                    raise WorkError("다른 창에서 업무가 바뀌었습니다. 새로고침 후 다시 시도하세요.")
            else:
                db.execute("INSERT INTO docs VALUES (?,1,?)", (plan.key, self.encode(data)))
        plan.revision += 1

    def save_settings(self, key, data, previous):
        with self.transaction() as db:
            row = db.execute("SELECT body FROM docs WHERE key=?", (key,)).fetchone()
            if row and self.decode(row[0]) != previous:
                raise WorkError("다른 창에서 수정했습니다. 새로고침 후 다시 시도하세요.")
            db.execute("INSERT OR REPLACE INTO docs VALUES (?,0,?)", (key, self.encode(data)))

    def remove_done(self, plan):
        remaining = [t for t in plan.tasks if t.action(plan.kind) != "완료"]
        updated = replace(plan, tasks=remaining, revision=plan.revision+1)
        with self.transaction() as db:
            if remaining:
                change = db.execute("UPDATE docs SET body=?,revision=revision+1 WHERE key=? AND revision=?",
                                    (self.encode(asdict(updated)), plan.key, plan.revision))
            else:
                change = db.execute("DELETE FROM docs WHERE key=? AND revision=?", (plan.key, plan.revision))
            if not change.rowcount:
                raise WorkError("다른 창에서 업무가 바뀌었습니다. 새로고침 후 다시 시도하세요.")
            db.executemany("DELETE FROM imports WHERE key=?", [(t.import_key,) for t in plan.tasks
                           if t.import_key and t.action(plan.kind) == "완료"])

    @staticmethod
    def from_data(data):
        for item in data["tasks"]:
            item["steps"] = [Step(**s) for s in item["steps"]]
        data["tasks"] = [Task(**item) for item in data["tasks"]]
        return Plan(**data)

    def plans(self):
        with self.transaction() as db:
            return [self.from_data(self.decode(row[0])) for row in db.execute(
                "SELECT body FROM docs WHERE revision>0 ORDER BY rowid DESC")]

    def get_plan(self, key):
        data = self.get(key)
        if not data:
            raise WorkError("현재 계정에 이 업무가 없습니다. 태블릿 계정을 확인하세요.")
        return self.from_data(data)

    def import_spoiler(self):
        """Only explicitly exported items, never read Spoiler's message history."""
        failed = 0
        for path in sorted((self.folder / "inbox").glob("*.task")):
            try:
                if path.stat().st_size > 256000:
                    raise ValueError
                event = json.loads(unprotect(path.read_bytes(), b"HDHkakao.Task.v1").decode("utf-8-sig"))
                key = digest(event["chat_id"] + "/" + event["log_id"])
                if event["account_id"] != self.account or path.stem != key:
                    raise ValueError
                task = Task(event["title"], event["title"], event["chat_id"], manual=True, import_key=key,
                            note=event["time"] + " · " + event.get("category", "직접 확인") + "\n" + event["text"])
                with self.transaction() as db:
                    if db.execute("INSERT OR IGNORE INTO imports VALUES (?)", (key,)).rowcount:
                        row = db.execute("SELECT body FROM docs WHERE key='inbox'").fetchone()
                        plan = self.from_data(self.decode(row[0])) if row else Plan("Spoiler · 답장할 대화", FOLLOWUP, [], "inbox")
                        plan.tasks.insert(0, task)
                        plan.revision += 1
                        db.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?)",
                                   (plan.key, plan.revision, self.encode(asdict(plan))))
                path.unlink(missing_ok=True)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                failed += 1
        return failed

    def bind_run(self, key, run_id, selected, mappings):
        plan = self.get_plan(key)
        plan.validate_selection(selected, mappings)
        by_number = {r.row_number: (i, r) for i, r in selected}
        for task in plan.tasks:
            for step in task.steps:
                if step.number in by_number:
                    index, row = by_number[step.number]
                    step.status, step.run, step.index = "running", run_id, index
                    step.text = row.text
                    step.due = row.scheduled_at.isoformat() if row.scheduled_at else ""
                    step.attachments = [str(path) for path in row.attachments]
                    step.image_bundle = row.image_bundle
                    task.room = task.room or resolve_chat_mapping(mappings, task.target) or ""
        self.save(plan)

    def reconcile(self, plan, journal):
        """Use committed journal outcomes, including recovery after an app crash."""
        runs = {}
        changed = False
        for task in plan.tasks:
            for step in task.steps:
                if step.status != "running":
                    continue
                if step.run not in runs:
                    runs[step.run] = journal.load_recovery(step.run)
                recovery = runs[step.run]
                if recovery.is_active:
                    continue
                result = next((r for r in recovery.results if r["row_index"] == step.index), {})
                status = result.get("status", "stopped" if step.index in recovery.pending_row_indexes else "unknown")
                safe_failure = step.index in recovery.retryable_row_indexes or result.get("failure_stage") == "mapping"
                if (result.get("partial") or status not in RETRYABLE | DONE
                        or (status == "error" and not safe_failure)):
                    status = "unknown"
                step.status = status
                changed = True
        if changed:
            self.save(plan)
