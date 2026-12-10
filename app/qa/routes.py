"""HTTP routes for the Quality Assurance workspace, mounted under /api/qa.

Built by a factory so this module never imports main.py or Collections code.
xCALLY access is read only here: listing recordings, agents, and audio.

Every route needs a signed-in QA staff member (session cookie), except
signing in and out. Sign-in is by username only (the QA team's choice), so it
says who is working rather than proving it. Whoever is signed in is the
evaluator or editor: the browser never sends a name. Managing staff needs the
QA manager.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.qa.audio import MAX_GSM_BYTES, filename_from_disposition, gsm_to_wav, identify
from app.domain import get_market
from app.qa.sampling import build_plan
from app.qa.scoring import TEMPLATES
from app.qa.auth import SESSION_COOKIE, SESSION_HOURS
from app.qa.store import QaRepository, STAFF_ROLES
from app.xcally import XcallyClient, XcallyError

LOCAL_ZONE = ZoneInfo("Africa/Accra")
MAX_PLAN_DAYS = 31
MAX_EVALUATORS = 50
OPEN_PATHS = {"/api/qa/auth/sign-in", "/api/qa/auth/sign-out"}


class ScorecardIn(BaseModel):
    name: str
    market: Optional[str] = None
    items: list[dict] = Field(default_factory=list)


class NoteIn(BaseModel):
    at: float
    text: str


class EvaluationIn(BaseModel):
    recording_id: int
    scorecard_id: str
    answers: dict[str, str]
    comment: str = ""
    agent_id: Optional[int] = None
    campaign: Optional[str] = None
    critical_fail: bool = False
    critical_reason: str = ""
    notes: list[NoteIn] = []
    started_at: Optional[str] = None   # when the evaluator opened the call, from their browser


class EvaluationEditIn(BaseModel):
    reason: str
    answers: dict[str, str]
    comment: str = ""
    critical_fail: bool = False
    critical_reason: str = ""
    notes: list[NoteIn] = []


class StaffIn(BaseModel):
    name: str
    role: str = "officer"


class SignInIn(BaseModel):
    username: str


class StaffUpdateIn(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None


def parse_evaluators(raw: str) -> list[str]:
    """Staff ids of the evaluators to share a sample among, sent as a JSON list."""
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError("Choose the QA evaluators from the staff list.") from exc
    if not isinstance(value, list) or any(not isinstance(staff_id, str) for staff_id in value):
        raise ValueError("Choose the QA evaluators from the staff list.")
    ids = list(dict.fromkeys(staff_id.strip() for staff_id in value if staff_id.strip()))
    if not 1 <= len(ids) <= MAX_EVALUATORS:
        raise ValueError(f"Choose between 1 and {MAX_EVALUATORS} QA evaluators.")
    return ids


def period(start: str, end: str) -> tuple[datetime, datetime]:
    """Inclusive local dates -> [start midnight, day after end midnight) in Africa/Accra."""
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError("Dates must be YYYY-MM-DD.") from exc
    if last < first:
        raise ValueError("The end date must be on or after the start date.")
    if (last - first).days + 1 > MAX_PLAN_DAYS:
        raise ValueError(f"Choose a period of at most {MAX_PLAN_DAYS} days.")
    return (datetime.combine(first, time(), LOCAL_ZONE),
            datetime.combine(last + timedelta(days=1), time(), LOCAL_ZONE))


def create_router(*, settings, executor, repository: QaRepository,
                  credentials: Callable[[Optional[str], Optional[str]], tuple[str, str]]) -> APIRouter:
    def signed_in(request: Request) -> dict:
        if hasattr(request.state, "qa_staff"):   # already checked for this request
            return request.state.qa_staff
        me = repository.session_staff(request.cookies.get(SESSION_COOKIE))
        if not me:
            raise HTTPException(status_code=401, detail="Sign in to the Quality Assurance workspace.")
        request.state.qa_staff = me
        return me

    def gate(request: Request) -> None:
        """Every QA route needs a session, except signing in and out."""
        if request.url.path not in OPEN_PATHS:
            signed_in(request)

    def manager(me: dict = Depends(signed_in)) -> dict:
        if me["role"] != "manager":
            raise HTTPException(status_code=403, detail="Only the QA manager can do this.")
        return me

    def supervisor(me: dict = Depends(signed_in)) -> dict:
        if me["role"] not in ("manager", "team_lead"):
            raise HTTPException(status_code=403, detail="Only the QA manager and team leads can see this.")
        return me

    router = APIRouter(prefix="/api/qa", tags=["qa"], dependencies=[Depends(gate)])

    # Sign-in (the only routes open without a session)

    @router.post("/auth/sign-in")
    async def sign_in(body: SignInIn, response: Response) -> dict:
        try:
            me, token = repository.sign_in(body.username)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        # HttpOnly: page scripts can't read it. SameSite=Strict: other sites can't send it.
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True,
                            samesite="strict", path="/api/qa")
        return {"me": me}

    @router.post("/auth/sign-out")
    async def sign_out(request: Request, response: Response) -> dict:
        repository.sign_out(request.cookies.get(SESSION_COOKIE))
        response.delete_cookie(SESSION_COOKIE, path="/api/qa")
        return {"signed_out": True}

    @router.get("/auth/me")
    async def whoami(me: dict = Depends(signed_in)) -> dict:
        return {"me": me}

    async def in_executor(fn):
        try:
            return await asyncio.get_running_loop().run_in_executor(executor, fn)
        except XcallyError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Scorecards (local only). Everyone signed in can read them; only the QA manager changes them.

    @router.get("/scorecard-templates")
    async def scorecard_templates() -> dict:
        return {"templates": TEMPLATES}

    @router.get("/scorecards")
    async def list_scorecards() -> dict:
        return {"scorecards": repository.list_scorecards()}

    @router.post("/scorecards", status_code=201)
    async def create_scorecard(body: ScorecardIn, me: dict = Depends(manager)) -> dict:
        try:
            return repository.create_scorecard(body.name, body.items, market=body.market)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/scorecards/{scorecard_id}")
    async def archive_scorecard(scorecard_id: str, me: dict = Depends(manager)) -> dict:
        if not repository.get_scorecard(scorecard_id):
            raise HTTPException(status_code=404, detail="Scorecard not found.")
        repository.archive_scorecard(scorecard_id)
        return {"archived": scorecard_id}

    # QA staff: who scores calls, who supervises

    @router.get("/staff")
    async def list_staff() -> dict:
        return {"staff": repository.list_staff(), "roles": STAFF_ROLES}

    @router.post("/staff", status_code=201)
    async def add_staff(body: StaffIn, me: dict = Depends(manager)) -> dict:
        try:
            return repository.add_staff(body.name, body.role)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.patch("/staff/{staff_id}")
    async def update_staff(staff_id: str, body: StaffUpdateIn, me: dict = Depends(manager)) -> dict:
        # Otherwise the last manager could lock everyone out of managing staff.
        if staff_id == me["id"] and (body.active is False or body.role not in (None, "manager")):
            raise HTTPException(status_code=422, detail="You can't remove your own manager access. Ask another manager.")
        try:
            return repository.update_staff(staff_id, **body.model_dump())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/throughput")
    async def throughput(start: str, end: str, me: dict = Depends(supervisor)) -> dict:
        try:
            first, last = (value.date() for value in period(start, end))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"rows": repository.throughput(first, last - timedelta(days=1))}

    # Sampling plans

    @router.post("/plans", status_code=201)
    async def create_plan(start: str = Form(...), end: str = Form(...), evaluators: str = Form(...),
                          campaign: Optional[str] = Form(None), market: str = Form("GH"),
                          username: Optional[str] = Form(None), password: Optional[str] = Form(None)) -> dict:
        try:
            staff = repository.evaluators(parse_evaluators(evaluators))
            market_code = get_market(market).code.value
            window_start, window_end = period(start, end)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        campaign = (campaign or "").strip() or None
        creds = credentials(username, password)
        excluded = repository.evaluated_recording_ids()

        def fetch():
            client = XcallyClient(settings, *creds)
            try:
                recordings = client.voice_recordings(window_start, window_end, queue_name=campaign)
                agent_names = {row["id"]: row.get("fullname") or row.get("name") for row in client.agents()}
            finally:
                client.close()
            return build_plan(recordings, [person["name"] for person in staff], excluded_recording_ids=excluded,
                              agent_names=agent_names, campaign_prefix=market_code)

        plan = await in_executor(fetch)
        # Staff names are unique, so each assignment can carry its evaluator's id.
        ids = {person["name"]: person["id"] for person in staff}
        for entry in plan["assignments"]:
            entry["evaluator_id"] = ids[entry["evaluator"]]
        return repository.save_plan(plan, period_start=start, period_end=end, campaign=campaign)

    @router.get("/plans")
    async def list_plans() -> dict:
        return {"plans": repository.list_plans()}

    @router.get("/plans/{plan_id}")
    async def get_plan(plan_id: str) -> dict:
        plan = repository.get_plan(plan_id)
        if not plan:
            raise HTTPException(status_code=404, detail="Sampling plan not found.")
        return plan

    # Recording audio (POST so credentials travel in the body, never the URL)

    @router.post("/recordings/{recording_id}/audio")
    async def recording_audio(recording_id: int, username: Optional[str] = Form(None),
                              password: Optional[str] = Form(None)):
        if recording_id <= 0:
            raise HTTPException(status_code=422, detail="Invalid recording ID.")
        creds = credentials(username, password)

        def open_stream():
            client = XcallyClient(settings, *creds)
            upstream = None
            try:
                upstream = client.recording_audio(recording_id)
                chunks = upstream.iter_content(chunk_size=64 * 1024)
                head = next(chunks, b"")
                info = identify(head, upstream.headers.get("Content-Type"),
                                filename_from_disposition(upstream.headers.get("Content-Disposition")))
                if info["media_type"] is None:
                    raise XcallyError(f"xCALLY returned {info['container']} instead of an audio file for recording {recording_id}.")
                return client, upstream, chunks, head, info
            except Exception:
                if upstream is not None:
                    upstream.close()
                client.close()
                raise

        client, upstream, chunks, head, info = await in_executor(open_stream)
        headers = {
            "Cache-Control": "no-store",
            "X-Recording-Format": info["container"],
            "X-Recording-Codec": info["codec"] or "unknown",
            "X-Recording-Playable": {True: "yes", False: "no", None: "unknown"}[info["playable"]],
        }

        if info.get("convert"):
            def convert():
                try:
                    data = bytearray(head)
                    for chunk in chunks:
                        data.extend(chunk)
                        if len(data) > MAX_GSM_BYTES:
                            raise XcallyError("This recording is too large to play in the browser.")
                    try:
                        return gsm_to_wav(bytes(data))
                    except (ValueError, RuntimeError) as exc:
                        raise XcallyError(f"Recording {recording_id} could not be converted for playback: {exc}") from exc
                finally:
                    upstream.close()
                    client.close()

            wav = await in_executor(convert)
            return Response(content=wav, media_type="audio/wav", headers=headers)

        def body():
            try:
                yield head
                yield from chunks
            finally:
                upstream.close()
                client.close()

        return StreamingResponse(body(), media_type=info["media_type"], headers=headers)

    # Evaluations (local only; xCALLY sync comes later)

    @router.post("/evaluations", status_code=201)
    async def create_evaluation(body: EvaluationIn, me: dict = Depends(signed_in)) -> dict:
        try:
            return repository.create_evaluation(**body.model_dump(), evaluator_id=me["id"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/evaluations/{evaluation_id}")
    async def edit_evaluation(evaluation_id: str, body: EvaluationEditIn, me: dict = Depends(signed_in)) -> dict:
        try:
            return repository.edit_evaluation(evaluation_id, **body.model_dump(), editor_id=me["id"])
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/evaluations/{evaluation_id}/edits")
    async def list_edits(evaluation_id: str) -> dict:
        if not repository.get_evaluation(evaluation_id):
            raise HTTPException(status_code=404, detail="Evaluation not found.")
        return {"edits": repository.list_edits(evaluation_id)}

    @router.get("/evaluations")
    async def list_evaluations(agent_id: Optional[int] = None, recording_id: Optional[int] = None) -> dict:
        return {"evaluations": repository.list_evaluations(agent_id=agent_id, recording_id=recording_id)}

    return router
