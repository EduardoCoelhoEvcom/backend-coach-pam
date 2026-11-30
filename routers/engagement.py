"""Avisos no celular, lembretes automáticos e PSE por exercício.

Avisos (Web Push):
  - GET    /push/public-key            → chave pública (o app precisa pra se inscrever)
  - POST   /push/subscribe             → este aparelho quer receber avisos
  - DELETE /push/subscribe             → não quer mais
  - POST   /athlete/checkins/later     → tocou em "Responder depois" (lembrete às 20h)

Agendador (Vercel Cron, com Authorization: Bearer $CRON_SECRET):
  - GET /cron/morning  → 9h de Brasília: pagamento e fim do plano
  - GET /cron/evening  → 20h de Brasília: check-in que ficou pra depois

PSE (esforço de 1 a 10) por exercício:
  - PUT /athlete/efforts
  - GET /athlete/training-sheets/{id}/efforts
  - GET /coach/training-sheets/{id}/efforts
"""
import hmac
import os
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlmodel import Session, SQLModel, select

from db import get_session
from models import CheckinPostpone, ExerciseEffort, PushSubscription, TrainingSheet, User
from security import get_current_user, require_role
from services.clock import today_br

router = APIRouter(tags=["engagement"])


# ============================================================
# Web Push
# ============================================================
class PublicKeyOut(SQLModel):
    public_key: Optional[str] = None
    enabled: bool = False


@router.get("/push/public-key", response_model=PublicKeyOut)
def push_public_key():
    from services.push import is_push_configured, vapid_public_key

    return PublicKeyOut(public_key=vapid_public_key(), enabled=is_push_configured())


class SubKeys(SQLModel):
    p256dh: str
    auth: str


class SubscribeIn(SQLModel):
    endpoint: str
    keys: SubKeys
    user_agent: Optional[str] = None


class UnsubscribeIn(SQLModel):
    endpoint: str


@router.post("/push/subscribe")
def push_subscribe(
    payload: SubscribeIn,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    endpoint = payload.endpoint.strip()
    if not endpoint.startswith("https://"):
        raise HTTPException(status_code=422, detail="Inscrição inválida.")
    sub = session.exec(select(PushSubscription).where(PushSubscription.endpoint == endpoint)).first()
    if sub is None:
        sub = PushSubscription(endpoint=endpoint, user_id=user.id, p256dh="", auth="")
    # O mesmo aparelho pode trocar de conta: o aviso vai pra quem entrou por último.
    sub.user_id = user.id
    sub.p256dh = payload.keys.p256dh
    sub.auth = payload.keys.auth
    sub.user_agent = (payload.user_agent or "")[:300] or None
    session.add(sub)
    session.commit()
    return {"ok": True}


@router.delete("/push/subscribe")
def push_unsubscribe(
    payload: UnsubscribeIn,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    sub = session.exec(select(PushSubscription).where(PushSubscription.endpoint == payload.endpoint.strip())).first()
    if sub and sub.user_id == user.id:
        session.delete(sub)
        session.commit()
    return {"ok": True}


@router.post("/athlete/checkins/later")
def athlete_checkin_later(
    session: Session = Depends(get_session),
    athlete: User = Depends(require_role("athlete")),
):
    """"Responder depois": às 20h, se ainda não respondeu, chega o lembrete."""
    today = today_br()
    exists = session.exec(
        select(CheckinPostpone).where(CheckinPostpone.athlete_id == athlete.id, CheckinPostpone.day == today)
    ).first()
    if not exists:
        session.add(CheckinPostpone(athlete_id=athlete.id, day=today))
        session.commit()
    return {"ok": True}


# ============================================================
# Agendador
# ============================================================
def _check_cron(authorization: Optional[str]) -> None:
    secret = os.getenv("CRON_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="CRON_SECRET não configurado.")
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {secret}"):
        raise HTTPException(status_code=401, detail="Não autorizado.")


@router.get("/cron/morning")
def cron_morning(
    authorization: Optional[str] = Header(default=None),
    session: Session = Depends(get_session),
):
    _check_cron(authorization)
    from services.reminders import run_morning

    return {"day": today_br().isoformat(), "sent": run_morning(session, today_br())}


@router.get("/cron/evening")
def cron_evening(
    authorization: Optional[str] = Header(default=None),
    session: Session = Depends(get_session),
):
    _check_cron(authorization)
    from services.reminders import run_evening

    return {"day": today_br().isoformat(), "sent": run_evening(session, today_br())}


# ============================================================
# PSE por exercício
# ============================================================
class EffortIn(SQLModel):
    training_sheet_id: int
    week_number: int
    day: str
    exercise_name: str
    pse: Optional[int] = None  # None apaga


class EffortOut(SQLModel):
    week_number: int
    day: str
    exercise_name: str
    pse: int
    updated_at: datetime


def _out(e: ExerciseEffort) -> EffortOut:
    return EffortOut(week_number=e.week_number, day=e.day, exercise_name=e.exercise_name, pse=e.pse, updated_at=e.updated_at)


@router.put("/athlete/efforts")
def athlete_set_effort(
    payload: EffortIn,
    session: Session = Depends(get_session),
    athlete: User = Depends(require_role("athlete")),
):
    sheet = session.get(TrainingSheet, payload.training_sheet_id)
    if not sheet or sheet.athlete_id != athlete.id:
        raise HTTPException(status_code=404, detail="Planilha não encontrada.")
    name = payload.exercise_name.strip()
    if not name or not payload.day.strip():
        raise HTTPException(status_code=422, detail="Informe o exercício.")
    if payload.pse is not None and not 1 <= payload.pse <= 10:
        raise HTTPException(status_code=422, detail="O PSE vai de 1 a 10.")
    row = session.exec(
        select(ExerciseEffort).where(
            ExerciseEffort.athlete_id == athlete.id,
            ExerciseEffort.training_sheet_id == sheet.id,
            ExerciseEffort.week_number == payload.week_number,
            ExerciseEffort.day == payload.day,
            ExerciseEffort.exercise_name == name,
        )
    ).first()
    if payload.pse is None:
        if row:
            session.delete(row)
            session.commit()
        return {"ok": True, "pse": None}
    row = row or ExerciseEffort(
        athlete_id=athlete.id, training_sheet_id=sheet.id, week_number=payload.week_number, day=payload.day, exercise_name=name, pse=payload.pse
    )
    row.pse = payload.pse
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    return {"ok": True, "pse": row.pse}


def _efforts(session: Session, sheet_id: int) -> List[EffortOut]:
    rows = session.exec(select(ExerciseEffort).where(ExerciseEffort.training_sheet_id == sheet_id)).all()
    return [_out(e) for e in rows]


@router.get("/athlete/training-sheets/{sheet_id}/efforts", response_model=List[EffortOut])
def athlete_efforts(
    sheet_id: int,
    session: Session = Depends(get_session),
    athlete: User = Depends(require_role("athlete")),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet or sheet.athlete_id != athlete.id:
        raise HTTPException(status_code=404, detail="Planilha não encontrada.")
    return _efforts(session, sheet_id)


@router.get("/coach/training-sheets/{sheet_id}/efforts", response_model=List[EffortOut])
def coach_efforts(
    sheet_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet or sheet.coach_id != coach.id:
        raise HTTPException(status_code=404, detail="Planilha não encontrada.")
    return _efforts(session, sheet_id)
