"""Local QA storage: QA staff, scorecard templates and evaluations, with xCALLY sync state.

Kept in its own SQLite file so clearing Collections history never touches QA data.
Each evaluation stores a snapshot of the scorecard items it was scored against,
so editing a scorecard later never changes past results. In the same way it
keeps the evaluator's name as it was when they scored, next to their staff id.

Who did what:
- `evaluator_id` / `evaluator`: the QA staff member who scored the call.
- `started_at` / `handle_seconds`: when they opened the call and how long it
  took them to submit; this gives officer throughput.
- `evaluation_edits`: every change made after submission, with who made it,
  when, why, and the scores before and after (PRD section 4, audit trail).
"""

from __future__ import annotations

import json
import math
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.qa import auth
from app.qa.scoring import comment_note, qa_tier, score, to_xcally_rating, validate_items

SYNC_STATES = {"not_synced", "synced", "failed"}
STAFF_ROLES = {"officer": "QA officer", "manager": "QA manager", "team_lead": "Team lead"}
EVALUATING_ROLES = {"officer", "manager"}   # who can be given calls to score
MAX_HANDLE_SECONDS = 4 * 3600   # a scoring panel open longer than this was left open, not worked on
CLOCK_SKEW_SECONDS = 120        # the browser's clock may run a little ahead of the server's
LOCAL_ZONE = ZoneInfo("Africa/Accra")
# Fields an edit may change; everything else (recording, agent, scorecard snapshot) is fixed.
EDITABLE_FIELDS = ("answers", "comment", "notes", "critical_note")
SCORE_FIELDS = ("percent", "raw_percent", "critical_failed", "critical_reason", "overall_fails")


def edit_refusal(editor: dict, evaluation: dict) -> str | None:
    """Decide whether `editor` may change an evaluation after it was submitted.

    Return None to allow the edit, or a short message saying why not; the
    message is shown to the person trying to edit.

    `editor` is a QA staff record: {"id", "name", "role", "active"}, where role
    is "officer", "manager" or "team_lead". `evaluation` is the stored
    evaluation, including "evaluator_id" (None on evaluations scored before the
    staff list existed), "created_at", "sync_status" and "edits" (how many
    times it was already changed).
    """
    # TODO(human)
    return None


def _parse_time(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("A time needs a time zone.")
    return moment


def handle_time(started_at: str | None, submitted_at: str) -> tuple[str | None, int | None]:
    """The officer's start time and seconds spent, or (None, None) when unusable.

    A missing, unreadable, future or implausibly old start time is dropped
    rather than refused: a browser clock glitch must never cost an officer
    their score, it only leaves this call out of the timing figures.
    """
    if not started_at:
        return None, None
    try:
        start, end = _parse_time(started_at), _parse_time(submitted_at)
    except (ValueError, TypeError):
        return None, None
    seconds = (end - start).total_seconds()
    if seconds < -CLOCK_SKEW_SECONDS or seconds > MAX_HANDLE_SECONDS:
        return None, None
    return start.astimezone(timezone.utc).isoformat(timespec="seconds"), max(0, round(seconds))


def clean_notes(notes: list[dict]) -> list[dict]:
    """Normalise the evaluator's timestamped notes on a recording.

    Each note arrives as {"at": seconds into the recording, "text": str} and
    is stored as JSON with the evaluation. Raise ValueError for a note the
    evaluator must fix; the message is shown to them as is.
    """
  
    if not isinstance(notes, list):
        raise ValueError("Notes must be a list")
    
    clean = []
    for note in notes:
        if not isinstance(note, dict):
            raise ValueError("Every notes needs a timestamp and text.")
        
        at = note.get("at")
        if (isinstance(at, bool) or not isinstance(at, (int, float))
            or at < 0 or (isinstance(at, float) and not math.isfinite(at))):
            raise ValueError("Every note needs a finite, non-negative timestamp in seconds.")
        text = note.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Every note needs text.")
        clean.append({"at": at, "text": text})
    
    return sorted(clean, key=lambda note: note["at"])
            


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class QaRepository:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scorecards (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, market TEXT,
                items TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS evaluations (
                id TEXT PRIMARY KEY, recording_id INTEGER NOT NULL,
                scorecard_id TEXT NOT NULL, scorecard_name TEXT NOT NULL, items TEXT NOT NULL,
                agent_id INTEGER, campaign TEXT, evaluator TEXT NOT NULL,
                answers TEXT NOT NULL, comment TEXT NOT NULL,
                percent REAL, critical_failed INTEGER NOT NULL,
                sync_status TEXT NOT NULL, synced_rating INTEGER, sync_error TEXT, synced_at TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            # Added with the 5/3/1 scorecard engine; older databases get the columns here.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(evaluations)")}
            # evaluator_id .. critical_note: added with the QA staff list and audit trail.
            for column, kind in (("raw_percent", "REAL"), ("overall_fails", "INTEGER"), ("critical_reason", "TEXT"), ("domains", "TEXT"),
                                 ("notes", "TEXT"), ("evaluator_id", "TEXT"), ("started_at", "TEXT"),
                                 ("handle_seconds", "INTEGER"), ("critical_note", "TEXT")):
                if column not in columns:
                    db.execute(f"ALTER TABLE evaluations ADD COLUMN {column} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS evaluations_recording ON evaluations(recording_id)")
            db.execute("CREATE INDEX IF NOT EXISTS evaluations_agent ON evaluations(agent_id)")
            db.execute("CREATE INDEX IF NOT EXISTS evaluations_evaluator ON evaluations(evaluator_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS plans (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, period_start TEXT NOT NULL,
                period_end TEXT NOT NULL, campaign TEXT, data TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS qa_staff (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS qa_staff_name ON qa_staff(lower(name))")
            # Sign-in, added after the staff list; older databases get the column here.
            if "username" not in {row["name"] for row in db.execute("PRAGMA table_info(qa_staff)")}:
                db.execute("ALTER TABLE qa_staff ADD COLUMN username TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS qa_staff_username ON qa_staff(username)")
            db.execute("""CREATE TABLE IF NOT EXISTS qa_sessions (
                token_hash TEXT PRIMARY KEY, staff_id TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS evaluation_edits (
                id TEXT PRIMARY KEY, evaluation_id TEXT NOT NULL, editor_id TEXT NOT NULL,
                editor_name TEXT NOT NULL, editor_role TEXT NOT NULL, reason TEXT NOT NULL,
                before TEXT NOT NULL, after TEXT NOT NULL, edited_at TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS evaluation_edits_evaluation ON evaluation_edits(evaluation_id)")
            self._adopt_typed_names(db)
            self._give_usernames(db)

    def _adopt_typed_names(self, db: sqlite3.Connection) -> None:
        """Bring evaluator names typed before the staff list into it, once.

        Every name used in a sampling plan or an evaluation becomes a QA
        officer (the QA manager can change roles afterwards), and evaluations
        without a staff id are linked to the staff member with that name.
        """
        if not db.execute("SELECT 1 FROM qa_staff LIMIT 1").fetchone():
            names = {row[0].strip() for row in db.execute("SELECT DISTINCT evaluator FROM evaluations")}
            for row in db.execute("SELECT data FROM plans"):
                names.update(entry.get("evaluator", "").strip() for entry in json.loads(row[0]).get("assignments", []))
            now = _now()
            seen: set[str] = set()
            for name in sorted(n for n in names if n):
                if name.lower() not in seen:
                    seen.add(name.lower())
                    db.execute("INSERT INTO qa_staff (id, name, role, active, created_at, updated_at) VALUES (?, ?, 'officer', 1, ?, ?)",
                               (str(uuid.uuid4()), name, now, now))
        db.execute("""UPDATE evaluations SET evaluator_id =
                      (SELECT id FROM qa_staff WHERE lower(qa_staff.name) = lower(trim(evaluations.evaluator)))
                      WHERE evaluator_id IS NULL""")

    @staticmethod
    def _give_usernames(db: sqlite3.Connection) -> None:
        """Staff added before sign-in existed get a username."""
        taken = {row[0] for row in db.execute("SELECT username FROM qa_staff WHERE username IS NOT NULL")}
        for row in db.execute("SELECT id, name FROM qa_staff WHERE username IS NULL ORDER BY created_at").fetchall():
            username = auth.make_username(row["name"], taken)
            taken.add(username)
            db.execute("UPDATE qa_staff SET username=? WHERE id=?", (username, row["id"]))

    # QA staff

    def add_staff(self, name: str, role: str) -> dict:
        """Add a person; their username (firstname.lastname) is made from the name."""
        name = " ".join(name.split())
        if not name:
            raise ValueError("A staff member needs a name.")
        if role not in STAFF_ROLES:
            raise ValueError(f"Role must be one of: {', '.join(STAFF_ROLES.values())}.")
        staff_id, now = str(uuid.uuid4()), _now()
        try:
            with self.connect() as db:
                taken = {row[0] for row in db.execute("SELECT username FROM qa_staff WHERE username IS NOT NULL")}
                db.execute("""INSERT INTO qa_staff (id, name, role, active, created_at, updated_at, username)
                              VALUES (?, ?, ?, 1, ?, ?, ?)""",
                           (staff_id, name, role, now, now, auth.make_username(name, taken)))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"{name} is already on the staff list.") from exc
        return self.get_staff(staff_id)

    # Sign-in

    def sign_in(self, username: str) -> tuple[dict, str]:
        """(staff, session token) for an active staff member's username, else ValueError."""
        with self.connect() as db:
            row = db.execute("SELECT * FROM qa_staff WHERE username=?", (username.strip().lower(),)).fetchone()
            if not row:
                raise ValueError("Nobody on the QA staff list has that username. Ask the QA manager for yours.")
            if not row["active"]:
                raise ValueError("This account is not active. Ask the QA manager.")
            token, digest = auth.new_session_token()
            expires = (datetime.now(timezone.utc) + timedelta(hours=auth.SESSION_HOURS)).isoformat(timespec="seconds")
            db.execute("DELETE FROM qa_sessions WHERE expires_at < ?", (_now(),))
            db.execute("INSERT INTO qa_sessions VALUES (?, ?, ?, ?)", (digest, row["id"], _now(), expires))
        return self._staff(row), token

    def session_staff(self, token: str | None) -> dict | None:
        """The active staff member a session token belongs to, or None."""
        if not token:
            return None
        with self.connect() as db:
            row = db.execute("""SELECT s.* FROM qa_sessions x JOIN qa_staff s ON s.id = x.staff_id
                                WHERE x.token_hash=? AND x.expires_at > ? AND s.active=1""",
                             (auth.token_hash(token), _now())).fetchone()
        return self._staff(row) if row else None

    def sign_out(self, token: str | None) -> None:
        if token:
            with self.connect() as db:
                db.execute("DELETE FROM qa_sessions WHERE token_hash=?", (auth.token_hash(token),))

    def update_staff(self, staff_id: str, *, name: str | None = None, role: str | None = None,
                     active: bool | None = None) -> dict:
        current = self.get_staff(staff_id)
        if not current:
            raise LookupError("Staff member not found.")
        name = current["name"] if name is None else " ".join(name.split())
        role = current["role"] if role is None else role
        active = current["active"] if active is None else active
        if not name:
            raise ValueError("A staff member needs a name.")
        if role not in STAFF_ROLES:
            raise ValueError(f"Role must be one of: {', '.join(STAFF_ROLES.values())}.")
        try:
            with self.connect() as db:
                db.execute("UPDATE qa_staff SET name=?, role=?, active=?, updated_at=? WHERE id=?",
                           (name, role, int(active), _now(), staff_id))
                if not active:   # a deactivated person is signed out at once
                    db.execute("DELETE FROM qa_sessions WHERE staff_id=?", (staff_id,))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"{name} is already on the staff list.") from exc
        return self.get_staff(staff_id)

    def get_staff(self, staff_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM qa_staff WHERE id=?", (staff_id,)).fetchone()
        return self._staff(row) if row else None

    def list_staff(self, *, active_only: bool = False) -> list[dict]:
        query = "SELECT * FROM qa_staff" + (" WHERE active=1" if active_only else "") + " ORDER BY active DESC, lower(name)"
        with self.connect() as db:
            return [self._staff(row) for row in db.execute(query).fetchall()]

    def evaluators(self, staff_ids: list[str]) -> list[dict]:
        """The staff to share a sample among: active QA officers or managers, in name order."""
        chosen = []
        for staff_id in dict.fromkeys(staff_ids):
            staff = self.get_staff(staff_id)
            if not staff:
                raise ValueError("One of the chosen evaluators is not on the staff list.")
            if not staff["active"] or staff["role"] not in EVALUATING_ROLES:
                raise ValueError(f"{staff['name']} can't be given calls: only active QA officers and managers can.")
            chosen.append(staff)
        if not chosen:
            raise ValueError("Choose at least one QA evaluator.")
        return sorted(chosen, key=lambda staff: staff["name"].lower())

    @staticmethod
    def _staff(row: sqlite3.Row) -> dict:
        # Known fields only, so a column left by an earlier version never leaks out.
        data = {key: row[key] for key in ("id", "name", "role", "active", "created_at", "updated_at", "username")}
        data["active"] = bool(data["active"])
        data["role_label"] = STAFF_ROLES.get(data["role"], data["role"])
        return data

    # Sampling plans

    def save_plan(self, plan: dict, *, period_start: str, period_end: str, campaign: str | None) -> dict:
        record = {"id": str(uuid.uuid4()), "created_at": _now(), "period_start": period_start,
                  "period_end": period_end, "campaign": campaign, **plan}
        with self.connect() as db:
            db.execute("INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?)",
                       (record["id"], record["created_at"], period_start, period_end, campaign, json.dumps(plan)))
        return record

    def get_plan(self, plan_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        return {**{k: data[k] for k in ("id", "created_at", "period_start", "period_end", "campaign")},
                **json.loads(data["data"])}

    def list_plans(self, limit: int = 20) -> list[dict]:
        """Newest first, without the call lists."""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM plans ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            plan = json.loads(row["data"])
            result.append({"id": row["id"], "created_at": row["created_at"], "period_start": row["period_start"],
                           "period_end": row["period_end"], "campaign": row["campaign"],
                           "market": plan.get("thresholds", {}).get("campaign_prefix"),
                           "evaluators": [entry["evaluator"] for entry in plan["assignments"]],
                           "agents": sum(len(entry["agents"]) for entry in plan["assignments"])})
        return result

    def evaluated_recording_ids(self) -> set[int]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT DISTINCT recording_id FROM evaluations").fetchall()}

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    # Scorecards

    def create_scorecard(self, name: str, items: list[dict], market: str | None = None) -> dict:
        if not name.strip():
            raise ValueError("A scorecard needs a name.")
        now = _now()
        scorecard_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("INSERT INTO scorecards VALUES (?, ?, ?, ?, 0, ?, ?)",
                       (scorecard_id, name.strip(), market, json.dumps(validate_items(items)), now, now))
        return self.get_scorecard(scorecard_id)

    def get_scorecard(self, scorecard_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM scorecards WHERE id=?", (scorecard_id,)).fetchone()
        return self._scorecard(row) if row else None

    def list_scorecards(self, include_archived: bool = False) -> list[dict]:
        query = "SELECT * FROM scorecards" + ("" if include_archived else " WHERE archived=0") + " ORDER BY name"
        with self.connect() as db:
            return [self._scorecard(row) for row in db.execute(query).fetchall()]

    def archive_scorecard(self, scorecard_id: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE scorecards SET archived=1, updated_at=? WHERE id=?", (_now(), scorecard_id))

    @staticmethod
    def _scorecard(row: sqlite3.Row) -> dict:
        data = dict(row)
        data["items"] = json.loads(data["items"])
        data["archived"] = bool(data["archived"])
        return data

    # Evaluations

    @staticmethod
    def _scored(items: list[dict], answers: dict[str, str], critical_fail: bool, critical_reason: str,
                notes: list[dict] | None) -> dict:
        """The stored score columns for one set of answers against a scorecard snapshot."""
        if critical_fail and not critical_reason.strip():
            raise ValueError("Give a reason for the critical fail.")
        notes = clean_notes(notes or [])
        result = score(items, answers, critical_fail)
        # The reason records every trigger: the evaluator's own, then the auto-fails.
        labels = {item["key"]: item["label"] for item in items}
        note = critical_reason.strip() if critical_fail else ""
        reasons = ([note] if note else []) + [labels[key] for key in result["auto_failed"]]
        return {
            "answers": json.dumps(answers), "percent": result["percent"],
            "critical_failed": int(result["critical_failed"]), "raw_percent": result["raw_percent"],
            "overall_fails": result["overall_fails"], "critical_reason": "; ".join(reasons),
            "critical_note": note, "domains": json.dumps(result["domains"]), "notes": json.dumps(notes),
        }

    def create_evaluation(self, *, recording_id: int, scorecard_id: str, evaluator_id: str,
                          answers: dict[str, str], comment: str = "",
                          agent_id: int | None = None, campaign: str | None = None,
                          critical_fail: bool = False, critical_reason: str = "",
                          notes: list[dict] | None = None, started_at: str | None = None) -> dict:
        scorecard = self.get_scorecard(scorecard_id)
        if not scorecard or scorecard["archived"]:
            raise ValueError("Choose an active scorecard.")
        evaluator = self.get_staff(evaluator_id) if evaluator_id else None
        if not evaluator or not evaluator["active"] or evaluator["role"] not in EVALUATING_ROLES:
            raise ValueError("Choose your name: only active QA officers and managers can score calls.")
        items = validate_items(scorecard["items"])
        now = _now()
        started_at, handle_seconds = handle_time(started_at, now)
        evaluation_id = str(uuid.uuid4())
        row = {
            "id": evaluation_id, "recording_id": recording_id, "scorecard_id": scorecard["id"],
            "scorecard_name": scorecard["name"], "items": json.dumps(items), "agent_id": agent_id,
            "campaign": campaign, "evaluator": evaluator["name"], "evaluator_id": evaluator["id"],
            "comment": comment, "sync_status": "not_synced", "created_at": now, "updated_at": now,
            "started_at": started_at, "handle_seconds": handle_seconds,
            **self._scored(items, answers, critical_fail, critical_reason, notes),
        }
        with self.connect() as db:
            db.execute(f"INSERT INTO evaluations ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       tuple(row.values()))
        return self.get_evaluation(evaluation_id)

    def edit_evaluation(self, evaluation_id: str, *, editor_id: str, reason: str, answers: dict[str, str],
                        comment: str = "", critical_fail: bool = False, critical_reason: str = "",
                        notes: list[dict] | None = None) -> dict:
        """Change a submitted evaluation and log who changed it, when, why, and what it was before.

        The call is re-scored against the evaluation's own scorecard snapshot,
        never the current scorecard. A synced score goes back to not synced so
        xCALLY gets the new rating.
        """
        evaluation = self.get_evaluation(evaluation_id)
        if not evaluation:
            raise LookupError("Evaluation not found.")
        editor = self.get_staff(editor_id) if editor_id else None
        if not editor or not editor["active"]:
            raise ValueError("Choose who is making the change: an active member of the QA staff list.")
        refusal = edit_refusal(editor, evaluation)
        if refusal:
            raise PermissionError(refusal)
        if not reason.strip():
            raise ValueError("Give a reason for the change.")
        changed = self._scored(evaluation["items"], answers, critical_fail, critical_reason, notes)
        changed["comment"] = comment
        before = {field: evaluation[field] for field in (*EDITABLE_FIELDS, *SCORE_FIELDS)}
        before["critical_note"] = before["critical_note"] or ""   # None on evaluations scored before it was kept
        after = {field: json.loads(changed[field]) if field in ("answers", "notes") else changed[field]
                 for field in (*EDITABLE_FIELDS, *SCORE_FIELDS)}
        after["critical_failed"] = bool(after["critical_failed"])
        if all(before[field] == after[field] for field in EDITABLE_FIELDS):
            raise ValueError("Nothing was changed.")
        now = _now()
        changed["sync_status"] = "not_synced" if evaluation["sync_status"] == "synced" else evaluation["sync_status"]
        with self.connect() as db:
            db.execute(f"UPDATE evaluations SET {', '.join(f'{c}=?' for c in changed)}, updated_at=? WHERE id=?",
                       (*changed.values(), now, evaluation_id))
            db.execute("INSERT INTO evaluation_edits VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (str(uuid.uuid4()), evaluation_id, editor["id"], editor["name"], editor["role"],
                        reason.strip(), json.dumps(before), json.dumps(after), now))
        return self.get_evaluation(evaluation_id)

    def list_edits(self, evaluation_id: str) -> list[dict]:
        """Oldest first, so the list reads as the evaluation's history."""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM evaluation_edits WHERE evaluation_id=? ORDER BY edited_at, rowid",
                              (evaluation_id,)).fetchall()
        return [{**dict(row), "before": json.loads(row["before"]), "after": json.loads(row["after"])} for row in rows]

    def throughput(self, first: date, last: date) -> list[dict]:
        """Calls scored per evaluator per local day, with timing, for [first, last] inclusive."""
        start = datetime.combine(first, datetime.min.time(), LOCAL_ZONE).astimezone(timezone.utc)
        end = datetime.combine(last + timedelta(days=1), datetime.min.time(), LOCAL_ZONE).astimezone(timezone.utc)
        with self.connect() as db:
            rows = db.execute("""SELECT evaluator_id, evaluator, created_at, handle_seconds, critical_failed
                                 FROM evaluations WHERE created_at >= ? AND created_at < ?""",
                              (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).fetchall()
            edits = db.execute("""SELECT editor_id, editor_name, edited_at FROM evaluation_edits
                                  WHERE edited_at >= ? AND edited_at < ?""",
                               (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).fetchall()
        staff = {s["id"]: s["name"] for s in self.list_staff()}
        totals: dict[tuple, dict] = {}

        def bucket(person_id, name, moment):
            day = _parse_time(moment).astimezone(LOCAL_ZONE).date().isoformat()
            key = (person_id or name, day)
            if key not in totals:
                totals[key] = {"evaluator_id": person_id, "evaluator": staff.get(person_id, name), "day": day,
                               "evaluated": 0, "critical_fails": 0, "timed": 0, "handle_seconds": 0, "edits_made": 0}
            return totals[key]

        for row in rows:
            entry = bucket(row["evaluator_id"], row["evaluator"], row["created_at"])
            entry["evaluated"] += 1
            entry["critical_fails"] += row["critical_failed"]
            if row["handle_seconds"] is not None:
                entry["timed"] += 1
                entry["handle_seconds"] += row["handle_seconds"]
        for row in edits:
            bucket(row["editor_id"], row["editor_name"], row["edited_at"])["edits_made"] += 1
        result = []
        for entry in totals.values():
            timed, total = entry.pop("timed"), entry.pop("handle_seconds")
            entry["average_seconds"] = round(total / timed) if timed else None
            entry["timed_calls"] = timed
            result.append(entry)
        return sorted(result, key=lambda e: (e["day"], e["evaluator"].lower()))

    _SELECT_EVALUATIONS = ("SELECT e.*, (SELECT COUNT(*) FROM evaluation_edits x WHERE x.evaluation_id = e.id) AS edits"
                           " FROM evaluations e")

    def get_evaluation(self, evaluation_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(f"{self._SELECT_EVALUATIONS} WHERE e.id=?", (evaluation_id,)).fetchone()
        return self._evaluation(row) if row else None

    def list_evaluations(self, *, agent_id: int | None = None, recording_id: int | None = None,
                         sync_status: str | None = None) -> list[dict]:
        clauses, params = [], []
        for column, value in (("agent_id", agent_id), ("recording_id", recording_id), ("sync_status", sync_status)):
            if value is not None:
                clauses.append(f"e.{column}=?")
                params.append(value)
        query = self._SELECT_EVALUATIONS + (f" WHERE {' AND '.join(clauses)}" if clauses else "") + " ORDER BY e.created_at DESC"
        with self.connect() as db:
            return [self._evaluation(row) for row in db.execute(query, params).fetchall()]

    def sync_payload(self, evaluation: dict) -> dict:
        """Fields to PUT on /voice/recordings/{recording_id}."""
        return {
            "rating": to_xcally_rating(evaluation["percent"], evaluation["critical_failed"]),
            "commentNote": comment_note(evaluation["scorecard_name"], evaluation["percent"],
                                        evaluation["critical_failed"], evaluation["comment"]),
        }

    def mark_synced(self, evaluation_id: str, rating: int | None) -> None:
        now = _now()
        with self.connect() as db:
            db.execute("""UPDATE evaluations SET sync_status='synced', synced_rating=?, sync_error=NULL,
                          synced_at=?, updated_at=? WHERE id=?""", (rating, now, now, evaluation_id))

    def mark_sync_failed(self, evaluation_id: str, error: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE evaluations SET sync_status='failed', sync_error=?, updated_at=? WHERE id=?",
                       (error, _now(), evaluation_id))

    @staticmethod
    def _evaluation(row: sqlite3.Row) -> dict:
        data = dict(row)
        data["items"] = json.loads(data["items"])
        data["answers"] = json.loads(data["answers"])
        data["critical_failed"] = bool(data["critical_failed"])
        data["domains"] = json.loads(data.get("domains") or "[]")
        data["notes"] = json.loads(data.get("notes") or "[]")
        data["tier"] = qa_tier(data["percent"], data["critical_failed"])
        return data
