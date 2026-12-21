"""Rotas do coach.

Inclui:
  - /coach/athletes (GET, POST)
  - /coach/athletes/{athlete_id}/exercise-rms (GET, POST)
  - /coach/athletes/{athlete_id}/exercise-rms/current (GET)
  - /coach/athletes/{athlete_id}/exercise-rms/current/all (GET)
  - /coach/athletes/{athlete_id}/exercise-rms/history (GET)
  - /coach/dashboard (GET)
  - /coach/training-sheets (GET, POST)
  - /coach/training-sheets/{sheet_id} (GET)
  - /coach/training-sheets/{sheet_id}/dates (PATCH)
  - /coach/training-sheets/{sheet_id}/plan (PUT)
  - /coach/training-sheets/{sheet_id}/duplicate (POST)
  - /coach/training-sheets/{sheet_id}/executions (GET)
"""
import json
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import EmailStr
from sqlalchemy import desc, func
from sqlmodel import Session, SQLModel, select

from db import get_session
from models import (
    AthleteExerciseRMHistory,
    AthletePlan,
    Exercise,
    TrainingDayCompletion,
    TrainingSetExecution,
    TrainingSheet,
    User,
)
from schemas import (
    DuplicateTrainingSheetRequest,
    ExerciseRMCurrentItem,
    ExerciseRMSetBody,
    SetExecutionOut,
    TrainingPlanUpdate,
    TrainingSheetCreate,
    TrainingSheetDatesUpdate,
    TrainingSheetDetail,
    TrainingSheetRead,
    UnlockWeekIn,
)
from security import get_password_hash, require_role, revoke_all_user_tokens
from services.clock import today_br
from services.training_plan import (
    build_default_plan,
    compute_end_date,
    normalize_plan_for_sheet,
)
from services.training_plan import week_start as plan_week_start

router = APIRouter(tags=["coach"])


def _owned_athlete_or_error(session: Session, coach: User, athlete_id: int) -> User:
    """Retorna o atleta SE ele pertencer a este coach. Senão, 404/403.

    Isola os dados por coach: um coach só acessa os próprios atletas.
    """
    athlete = session.get(User, athlete_id)
    if not athlete or athlete.role != "athlete":
        raise HTTPException(status_code=404, detail="Atleta não encontrado.")
    if athlete.coach_id != coach.id:
        raise HTTPException(
            status_code=403,
            detail="Este atleta não pertence a você.",
        )
    return athlete


# ---------- Schemas locais ----------
class CoachDashboardResponse(SQLModel):
    athletes_total: int
    sheets_total: int
    executions_total: int
    executions_today: int
    days_completed_today: int
    days_completed_total: int


class UserRead(SQLModel):
    id: int
    name: str
    email: str
    whatsapp: Optional[str] = None
    # True enquanto o atleta não trocou a senha provisória ("Não entrou ainda").
    must_change_password: bool = False


# Planos que a coach escolhe no "+ Novo atleta" (tabela de preços da Coach Pâm).
# Valor mensal por frequência; no Experience o Pix tem 5% de desconto no total.
PLAN_OPTIONS = {
    "experience": {"plan_name": "Experience", "months_total": 6, "prices": {2: 190.0, 3: 250.0, 5: 370.0}},
    "avulso": {"plan_name": "Mês avulso", "months_total": None, "prices": {2: 230.0, 3: 310.0, 5: 460.0}},
    # Time de competição: valor fixo por mês, sem dias por semana definidos.
    "competicao": {"plan_name": "Time de competição", "months_total": None, "flat_price": 100.0},
    # Plano antigo: a coach digita o valor (e a duração, se tiver).
    "antigo": {"plan_name": "Plano antigo", "months_total": None, "custom_price": True},
}


def plan_for(
    plan: str,
    frequency: Optional[int],
    custom_price: Optional[float] = None,
    custom_months: Optional[int] = None,
) -> Optional[dict]:
    """Plano + frequência -> campos do AthletePlan (None se não existir)."""
    opt = PLAN_OPTIONS.get(plan)
    if opt and opt.get("custom_price"):
        if custom_price is None or custom_price < 0 or (custom_months is not None and custom_months < 1):
            return None
        return {"plan_name": opt["plan_name"], "months_total": custom_months, "monthly_price": custom_price}
    if opt and "flat_price" in opt:
        return {"plan_name": opt["plan_name"], "months_total": opt["months_total"], "monthly_price": opt["flat_price"]}
    freq = frequency or 2  # app antigo não manda a frequência (preço antigo = 2x)
    if not opt or freq not in opt["prices"]:
        return None
    return {
        "plan_name": f"{opt['plan_name']} · {freq}x na semana" if frequency else opt["plan_name"],
        "months_total": opt["months_total"],
        "monthly_price": opt["prices"][freq],
    }


class AthleteCreate(SQLModel):
    name: str
    email: EmailStr
    # Sem senha, o backend gera uma provisória (ex.: PAM-7K4Q2X).
    password: Optional[str] = None
    whatsapp: Optional[str] = None
    plan: Optional[str] = None  # "experience" | "avulso" | "competicao" | "antigo"
    frequency: Optional[int] = None  # 2 | 3 | 5 treinos por semana (não vale pro time de competição)
    custom_price: Optional[float] = None  # só no plano antigo
    custom_months: Optional[int] = None  # só no plano antigo (opcional)
    start_date: Optional[date] = None


class AthleteRead(SQLModel):
    id: int
    name: str
    email: str
    role: str
    whatsapp: Optional[str] = None
    must_change_password: bool = False
    # Só vem na resposta do cadastro: a coach repassa pro atleta.
    temp_password: Optional[str] = None
    plan_name: Optional[str] = None
    start_date: Optional[date] = None


def _generate_athlete_password() -> str:
    """Senha provisória legível, no formato PAM-XXXXXX (sem letras ambíguas)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "PAM-" + "".join(secrets.choice(alphabet) for _ in range(6))


# ============================================================
# Atletas
# ============================================================
@router.get("/coach/athletes", response_model=List[UserRead])
def list_athletes(
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    stmt = select(User).where(
        User.role == "athlete",
        User.coach_id == coach.id,
    )
    return session.exec(stmt).all()


@router.post("/coach/athletes", response_model=AthleteRead)
def create_athlete_for_coach(
    payload: AthleteCreate,
    session: Session = Depends(get_session),
    current_coach: User = Depends(require_role("coach")),
):
    """Cadastra um atleta da coach ("+ Novo atleta").

    A senha é sempre provisória: o atleta é obrigado a criar a dele no
    primeiro acesso. Se `password` não vier, o backend gera uma e devolve em
    `temp_password` (é a única vez que ela aparece).
    """
    from models import get_user_by_email
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Informe o nome do atleta.")
    existing = get_user_by_email(payload.email.strip().lower(), session)
    if existing:
        raise HTTPException(
            status_code=400,
            detail="Já existe um usuário com esse e-mail.",
        )
    plan = None
    if payload.plan:
        plan = plan_for(payload.plan, payload.frequency, payload.custom_price, payload.custom_months)
        if plan is None:
            raise HTTPException(status_code=422, detail="Plano inválido.")

    temp_password = payload.password or _generate_athlete_password()
    start = payload.start_date or today_br()
    user = User(
        name=name,
        email=payload.email.strip().lower(),
        password_hash=get_password_hash(temp_password),
        role="athlete",
        status_pagamento="ok",
        vencimento=start + timedelta(days=30),
        due_day=(start + timedelta(days=30)).day,
        coach_id=current_coach.id,
        must_change_password=True,
        whatsapp=(payload.whatsapp or "").strip() or None,
    )
    session.add(user)
    session.flush()
    if plan:
        session.add(AthletePlan(athlete_id=user.id, start_date=start, **plan))
    session.commit()
    session.refresh(user)

    return AthleteRead(
        id=user.id,
        name=user.name,
        email=user.email,
        role=user.role,
        whatsapp=user.whatsapp,
        must_change_password=True,
        temp_password=None if payload.password else temp_password,
        plan_name=plan["plan_name"] if plan else None,
        start_date=start,
    )


class AthleteUpdate(SQLModel):
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    whatsapp: Optional[str] = None
    vencimento: Optional[date] = None
    # Pagamento: dia do mês combinado, "mensal" | "integral" e link de cartão só dele.
    due_day: Optional[int] = None
    payment_mode: Optional[str] = None
    payment_link: Optional[str] = None


class AthleteProfile(SQLModel):
    id: int
    name: str
    email: str
    whatsapp: Optional[str] = None
    vencimento: Optional[date] = None
    must_change_password: bool = False
    due_day: Optional[int] = None
    payment_mode: str = "mensal"
    payment_link: Optional[str] = None


class AthleteRemove(SQLModel):
    confirm_name: str


def _my_athlete(session: Session, coach: User, athlete_id: int) -> User:
    athlete = session.get(User, athlete_id)
    if not athlete or athlete.role != "athlete" or athlete.coach_id != coach.id:
        raise HTTPException(status_code=404, detail="Atleta não encontrado.")
    return athlete


def _profile(a: User) -> AthleteProfile:
    return AthleteProfile(
        id=a.id,
        name=a.name,
        email=a.email,
        whatsapp=a.whatsapp,
        vencimento=a.vencimento,
        must_change_password=a.must_change_password,
        due_day=a.due_day,
        payment_mode=a.payment_mode or "mensal",
        payment_link=a.payment_link,
    )


@router.get("/coach/athletes/{athlete_id}/profile", response_model=AthleteProfile)
def get_athlete_profile(
    athlete_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    return _profile(_my_athlete(session, coach, athlete_id))


@router.patch("/coach/athletes/{athlete_id}", response_model=AthleteProfile)
def update_athlete(
    athlete_id: int,
    payload: AthleteUpdate,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Edita o cadastro. Só mexe nos campos enviados."""
    from models import get_user_by_email
    athlete = _my_athlete(session, coach, athlete_id)
    sent = payload.model_fields_set
    if "name" in sent:
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="Informe o nome do atleta.")
        athlete.name = name
    if "email" in sent:
        if not payload.email:
            raise HTTPException(status_code=422, detail="Informe o e-mail do atleta.")
        email = payload.email.strip().lower()
        other = get_user_by_email(email, session)
        if other and other.id != athlete.id:
            raise HTTPException(status_code=400, detail="Já existe um usuário com esse e-mail.")
        athlete.email = email
    if "whatsapp" in sent:
        athlete.whatsapp = (payload.whatsapp or "").strip() or None
    if "vencimento" in sent:
        athlete.vencimento = payload.vencimento
        # A data nova define o dia combinado, a não ser que o dia venha junto.
        if payload.vencimento and "due_day" not in sent:
            athlete.due_day = payload.vencimento.day
    if "due_day" in sent:
        if payload.due_day is not None and not 1 <= payload.due_day <= 31:
            raise HTTPException(status_code=422, detail="O dia do vencimento vai de 1 a 31.")
        athlete.due_day = payload.due_day
    if "payment_mode" in sent:
        if payload.payment_mode not in ("mensal", "integral"):
            raise HTTPException(status_code=422, detail="Forma de pagamento inválida.")
        athlete.payment_mode = payload.payment_mode
    if "payment_link" in sent:
        link = (payload.payment_link or "").strip()
        if link and not link.startswith("http"):
            raise HTTPException(status_code=422, detail="O link do cartão precisa começar com https://")
        athlete.payment_link = link or None
    session.add(athlete)
    session.commit()
    session.refresh(athlete)
    return _profile(athlete)


@router.post("/coach/athletes/{athlete_id}/reset-password")
def reset_athlete_password(
    athlete_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Gera uma senha provisória nova. Ela só aparece nesta resposta."""
    athlete = _my_athlete(session, coach, athlete_id)
    temp = _generate_athlete_password()
    athlete.password_hash = get_password_hash(temp)
    athlete.must_change_password = True
    session.add(athlete)
    session.commit()
    revoke_all_user_tokens(athlete.id, session)
    return {"temp_password": temp}


@router.delete("/coach/athletes/{athlete_id}")
def remove_athlete(
    athlete_id: int,
    payload: AthleteRemove,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Apaga o atleta e todos os dados dele. Exige digitar o nome. Irreversível."""
    from routers.auth import delete_user_and_data
    athlete = _my_athlete(session, coach, athlete_id)
    if payload.confirm_name.strip().casefold() != athlete.name.strip().casefold():
        raise HTTPException(status_code=400, detail="O nome digitado não confere.")
    delete_user_and_data(session, athlete)
    return {"ok": True}


# ============================================================
# RMs por atleta
# ============================================================
@router.post("/coach/athletes/{athlete_id}/exercise-rms")
def coach_set_exercise_rm(
    athlete_id: int,
    body: ExerciseRMSetBody,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    _owned_athlete_or_error(session, coach, athlete_id)

    ex = session.get(Exercise, body.exercise_id)
    if not ex or not ex.is_active:
        raise HTTPException(status_code=404, detail="Exercício não encontrado.")
    if ex.coach_id is not None and ex.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Sem acesso a este exercício.")

    eff = body.effective_date or datetime.now(timezone.utc)

    last = session.exec(
        select(AthleteExerciseRMHistory)
        .where(AthleteExerciseRMHistory.athlete_id == athlete_id)
        .where(AthleteExerciseRMHistory.exercise_id == body.exercise_id)
        .order_by(desc(AthleteExerciseRMHistory.effective_date))
        .limit(1)
    ).first()

    # anti-duplicação: mesmo valor + mesmo dia → não cria
    if last is not None:
        same_value = abs(float(last.rm_value) - float(body.rm_value)) < 1e-6
        same_day = last.effective_date.date() == eff.date()
        if same_value and same_day:
            return {
                "ok": True,
                "created": False,
                "reason": "same_value_same_day",
                "id": last.id,
            }

    row = AthleteExerciseRMHistory(
        athlete_id=athlete_id,
        exercise_id=body.exercise_id,
        rm_value=float(body.rm_value),
        effective_date=eff,
        source="coach",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return {"ok": True, "created": True, "id": row.id}


@router.get("/coach/athletes/{athlete_id}/exercise-rms/current")
def get_current_exercise_rm(
    athlete_id: int,
    exercise_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    _owned_athlete_or_error(session, coach, athlete_id)
    stmt = (
        select(AthleteExerciseRMHistory)
        .where(AthleteExerciseRMHistory.athlete_id == athlete_id)
        .where(AthleteExerciseRMHistory.exercise_id == exercise_id)
        .order_by(desc(AthleteExerciseRMHistory.effective_date))
        .limit(1)
    )
    row = session.exec(stmt).first()
    return {"rm_value": row.rm_value if row else None}


@router.get("/coach/athletes/{athlete_id}/exercise-rms/current/all")
def get_current_all_exercise_rms(
    athlete_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    _owned_athlete_or_error(session, coach, athlete_id)
    stmt = (
        select(AthleteExerciseRMHistory)
        .where(AthleteExerciseRMHistory.athlete_id == athlete_id)
        .order_by(desc(AthleteExerciseRMHistory.effective_date))
    )
    rows = session.exec(stmt).all()

    latest: dict[int, float] = {}
    for r in rows:
        if r.exercise_id not in latest:
            latest[r.exercise_id] = r.rm_value

    # Movimentos que puxam o RM de outro herdam o valor do referenciado.
    pulling = session.exec(
        select(Exercise).where(
            Exercise.is_active == True,
            Exercise.rm_source_exercise_id != None,  # noqa: E711
        )
    ).all()
    for e in pulling:
        ref = latest.get(e.rm_source_exercise_id)
        if ref is not None:
            latest[e.id] = ref
    return latest


@router.get("/coach/athletes/{athlete_id}/exercise-rms/history")
def get_exercise_rm_history(
    athlete_id: int,
    exercise_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    _owned_athlete_or_error(session, coach, athlete_id)
    stmt = (
        select(AthleteExerciseRMHistory)
        .where(AthleteExerciseRMHistory.athlete_id == athlete_id)
        .where(AthleteExerciseRMHistory.exercise_id == exercise_id)
        .order_by(AthleteExerciseRMHistory.effective_date)
    )
    rows = session.exec(stmt).all()
    return [{"rm_value": r.rm_value, "effective_date": r.effective_date} for r in rows]


@router.get(
    "/coach/athletes/{athlete_id}/exercise-rms",
    response_model=List[ExerciseRMCurrentItem],
)
def coach_get_athlete_exercise_rms(
    athlete_id: int = Path(..., ge=1),
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    _owned_athlete_or_error(session, coach, athlete_id)

    exs = session.exec(
        select(Exercise)
        .where(
            Exercise.is_active == True,
            (Exercise.coach_id == None) | (Exercise.coach_id == coach.id),
        )
        .order_by(Exercise.name.asc())
    ).all()

    if not exs:
        return []

    ex_ids = [e.id for e in exs if e.id is not None]

    sub = (
        select(
            AthleteExerciseRMHistory.exercise_id,
            func.max(AthleteExerciseRMHistory.effective_date).label("max_dt"),
        )
        .where(AthleteExerciseRMHistory.athlete_id == athlete_id)
        .where(AthleteExerciseRMHistory.exercise_id.in_(ex_ids))
        .group_by(AthleteExerciseRMHistory.exercise_id)
        .subquery()
    )

    latest_rows = session.exec(
        select(AthleteExerciseRMHistory)
        .join(
            sub,
            (AthleteExerciseRMHistory.exercise_id == sub.c.exercise_id)
            & (AthleteExerciseRMHistory.effective_date == sub.c.max_dt),
        )
    ).all()

    latest_map = {r.exercise_id: r for r in latest_rows}
    own_value = {eid: r.rm_value for eid, r in latest_map.items()}

    out: List[ExerciseRMCurrentItem] = []
    for e in exs:
        row = latest_map.get(e.id)
        # Se o movimento puxa o RM de outro, usa o valor do referenciado.
        if e.rm_source_exercise_id:
            rm_value = own_value.get(e.rm_source_exercise_id)
            eff = None
        else:
            rm_value = row.rm_value if row else None
            eff = row.effective_date if row else None
        out.append(
            ExerciseRMCurrentItem(
                exercise_id=e.id,
                exercise_name=e.name,
                category_id=e.category_id,
                type=e.type,
                rm_value=rm_value,
                effective_date=eff,
                rm_source_exercise_id=e.rm_source_exercise_id,
            )
        )

    return out


# ============================================================
# Dashboard
# ============================================================
@router.get("/coach/dashboard", response_model=CoachDashboardResponse)
def coach_dashboard(
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    today = today_br()

    athletes_total = session.exec(
        select(func.count(func.distinct(TrainingSheet.athlete_id)))
        .where(TrainingSheet.coach_id == coach.id)
    ).one() or 0

    sheets_total = session.exec(
        select(func.count(TrainingSheet.id))
        .where(TrainingSheet.coach_id == coach.id)
    ).one() or 0

    executions_total = session.exec(
        select(func.count(TrainingSetExecution.id))
        .where(TrainingSetExecution.training_sheet_id.in_(
            select(TrainingSheet.id).where(TrainingSheet.coach_id == coach.id)
        ))
    ).one() or 0

    executions_today = session.exec(
        select(func.count(TrainingSetExecution.id))
        .where(
            TrainingSetExecution.date_completed == today,
            TrainingSetExecution.training_sheet_id.in_(
                select(TrainingSheet.id).where(TrainingSheet.coach_id == coach.id)
            ),
        )
    ).one() or 0

    days_completed_today = session.exec(
        select(func.count(TrainingDayCompletion.id))
        .where(
            TrainingDayCompletion.date_completed == today,
            TrainingDayCompletion.training_sheet_id.in_(
                select(TrainingSheet.id).where(TrainingSheet.coach_id == coach.id)
            ),
        )
    ).one() or 0

    days_completed_total = session.exec(
        select(func.count(TrainingDayCompletion.id))
        .where(
            TrainingDayCompletion.training_sheet_id.in_(
                select(TrainingSheet.id).where(TrainingSheet.coach_id == coach.id)
            )
        )
    ).one() or 0

    return CoachDashboardResponse(
        athletes_total=int(athletes_total),
        sheets_total=int(sheets_total),
        executions_total=int(executions_total),
        executions_today=int(executions_today),
        days_completed_today=int(days_completed_today),
        days_completed_total=int(days_completed_total),
    )


# ============================================================
# Planilhas
# ============================================================
@router.post("/coach/training-sheets", response_model=TrainingSheetRead)
def create_training_sheet(
    payload: TrainingSheetCreate,
    current_coach: User = Depends(require_role("coach")),
    session: Session = Depends(get_session),
):
    _owned_athlete_or_error(session, current_coach, payload.athlete_id)

    start = payload.start_date
    if not start:
        raise HTTPException(status_code=400, detail="start_date é obrigatório.")

    end = compute_end_date(start, payload.weeks)
    plan_dict = payload.plan or build_default_plan(payload.weeks, payload.same_weeks)

    sheet = TrainingSheet(
        athlete_id=payload.athlete_id,
        coach_id=current_coach.id,
        title=payload.title,
        weeks=payload.weeks,
        same_weeks=payload.same_weeks,
        plan=plan_dict,
        start_date=start,
        end_date=end,
    )
    session.add(sheet)
    session.commit()
    session.refresh(sheet)
    return sheet


@router.get("/coach/training-sheets", response_model=List[TrainingSheetRead])
def list_training_sheets(
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    stmt = select(TrainingSheet).where(TrainingSheet.coach_id == coach.id)
    return session.exec(stmt).all()


@router.delete("/coach/training-sheets/{sheet_id}")
def delete_training_sheet(
    sheet_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Apaga uma planilha e todas as execuções/correções ligadas a ela.

    Só o coach dono da planilha consegue apagar.
    """
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada.")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Essa planilha não é sua.")

    # Apaga execuções de séries vinculadas a esta planilha
    for row in session.exec(
        select(TrainingSetExecution).where(TrainingSetExecution.training_sheet_id == sheet_id)
    ).all():
        session.delete(row)

    session.delete(sheet)
    session.commit()
    return {"ok": True, "deleted_id": sheet_id}


@router.get("/coach/training-sheets/{sheet_id}", response_model=TrainingSheetDetail)
def get_training_sheet_detail(
    sheet_id: int,
    current_coach: User = Depends(require_role("coach")),
    session: Session = Depends(get_session),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != current_coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")

    if not sheet.plan:
        sheet.plan = build_default_plan(sheet.weeks or 4, sheet.same_weeks)
        session.add(sheet)
        session.commit()
        session.refresh(sheet)

    raw_plan = sheet.plan
    if isinstance(raw_plan, str):
        try:
            raw_plan = json.loads(raw_plan)
        except Exception:
            raw_plan = {"weeks": []}

    raw_plan = normalize_plan_for_sheet(
        session, coach_id=current_coach.id, raw_plan=raw_plan
    )

    return TrainingSheetDetail(
        id=sheet.id,
        title=sheet.title,
        athlete_id=sheet.athlete_id,
        coach_id=sheet.coach_id,
        weeks=sheet.weeks,
        same_weeks=sheet.same_weeks,
        plan=raw_plan,
        created_at=sheet.created_at,
        start_date=sheet.start_date,
        end_date=sheet.end_date,
        unlocked_week=sheet.unlocked_week,
    )


@router.patch(
    "/coach/training-sheets/{sheet_id}/dates",
    response_model=TrainingSheetRead,
)
def update_training_sheet_dates(
    sheet_id: int,
    payload: TrainingSheetDatesUpdate,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")

    sheet.start_date = payload.start_date
    sheet.end_date = compute_end_date(sheet.start_date, sheet.weeks)
    session.add(sheet)
    session.commit()
    session.refresh(sheet)
    return sheet


@router.post("/coach/training-sheets/{sheet_id}/unlock-week", response_model=TrainingSheetRead)
def unlock_training_week(
    sheet_id: int,
    payload: UnlockWeekIn,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Libera a semana N pro atleta agora, antes da segunda (None desfaz)."""
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")
    n = payload.week_number
    if n is not None and not (1 <= n <= (sheet.weeks or 0)):
        raise HTTPException(status_code=422, detail="Essa semana não existe na planilha.")
    sheet.unlocked_week = n
    session.add(sheet)
    session.commit()
    session.refresh(sheet)
    return sheet


def _announce_sheet(session: Session, sheet: TrainingSheet) -> None:
    """Aviso de treino novo pro atleta, se a planilha já começou. Nunca quebra o salvar."""
    try:
        from services.reminders import notify_new_sheet

        notify_new_sheet(session, sheet, today_br())
    except Exception:  # noqa: BLE001
        session.rollback()


@router.put("/coach/training-sheets/{sheet_id}/plan")
def update_training_sheet_plan(
    sheet_id: int,
    payload: TrainingPlanUpdate,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")

    normalized = normalize_plan_for_sheet(
        session, coach_id=coach.id, raw_plan=payload.plan
    )

    missing = []
    for w in normalized.get("weeks") or []:
        for d in w.get("days") or []:
            for ex in d.get("lpo_exercises") or []:
                name = (ex.get("name") or "").strip()
                is_complex = bool(ex.get("is_complex"))

                if is_complex:
                    if not ex.get("rm_exercise_id"):
                        missing.append({
                            "week": w.get("week_number"),
                            "day": d.get("day"),
                            "exercise": name,
                            "reason": "complex_missing_rm_exercise_id",
                        })
                else:
                    if not ex.get("exercise_id"):
                        missing.append({
                            "week": w.get("week_number"),
                            "day": d.get("day"),
                            "exercise": name,
                            "reason": "missing_exercise_id",
                        })

    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Há exercícios LPO sem exercise_id "
                           "(ou complex sem rm_exercise_id).",
                "items": missing,
            },
        )

    sheet.plan = normalized
    session.add(sheet)
    session.commit()
    _announce_sheet(session, sheet)
    return {"ok": True}


@router.post(
    "/coach/training-sheets/{sheet_id}/duplicate",
    response_model=TrainingSheetRead,
)
def duplicate_training_sheet(
    sheet_id: int,
    payload: DuplicateTrainingSheetRequest,
    session: Session = Depends(get_session),
    current_coach: User = Depends(require_role("coach")),
):
    original = session.get(TrainingSheet, sheet_id)
    if not original:
        raise HTTPException(
            status_code=404,
            detail="Planilha original não encontrada.",
        )
    if original.coach_id != current_coach.id:
        raise HTTPException(
            status_code=403,
            detail="Você não tem acesso a esta planilha.",
        )

    target_athlete = _owned_athlete_or_error(
        session, current_coach, payload.target_athlete_id
    )

    raw_plan = original.plan
    if isinstance(raw_plan, str):
        try:
            raw_plan = json.loads(raw_plan)
        except Exception:
            raw_plan = {"weeks": []}

    start = payload.start_date
    end = compute_end_date(start, original.weeks or 4)

    new_sheet = TrainingSheet(
        athlete_id=target_athlete.id,
        coach_id=current_coach.id,
        title=original.title,
        weeks=original.weeks,
        same_weeks=original.same_weeks,
        plan=raw_plan,
        start_date=start,
        end_date=end,
    )
    session.add(new_sheet)
    session.commit()
    session.refresh(new_sheet)
    _announce_sheet(session, new_sheet)
    session.refresh(new_sheet)
    return new_sheet


@router.delete("/coach/training-sheets/{sheet_id}/executions")
def coach_reset_day_executions(
    sheet_id: int,
    week_number: int,
    day: str,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Apaga as execuções de um dia específico (zera o treino).

    Útil quando o atleta quer recomeçar o treino que ficou "em andamento".
    Só o coach dono da planilha pode zerar.
    """
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")

    rows = session.exec(
        select(TrainingSetExecution).where(
            TrainingSetExecution.training_sheet_id == sheet_id,
            TrainingSetExecution.week_number == week_number,
            TrainingSetExecution.day == day,
        )
    ).all()
    deleted = len(rows)
    for r in rows:
        session.delete(r)
    session.commit()
    return {"ok": True, "deleted": deleted, "week_number": week_number, "day": day}


DAY_SLUGS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _past_week(session: Session, coach: User, sheet_id: int, week_number: int):
    """Planilha + início da semana, validando dono e se a semana já terminou."""
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")
    if week_number < 1 or week_number > (sheet.weeks or 0) or not sheet.start_date:
        raise HTTPException(status_code=404, detail="Semana não encontrada")
    week_start = plan_week_start(sheet.start_date, week_number)
    if week_start + timedelta(days=6) >= today_br():
        raise HTTPException(status_code=400, detail="Só dá pra marcar semanas que já terminaram.")
    return sheet, week_start


def _date_of_day(week_start: date, slug: str) -> date:
    """Data daquele dia da semana dentro da semana da planilha."""
    return week_start + timedelta(days=(DAY_SLUGS.index(slug) - week_start.weekday()) % 7)


@router.post("/coach/training-sheets/{sheet_id}/weeks/{week_number}/mark-done")
def coach_mark_week_done(
    sheet_id: int,
    week_number: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Marca como feito o que faltava numa semana que já passou.

    Não mexe no que o atleta já marcou (inclusive "errou" e "não fez").
    """
    sheet, week_start = _past_week(session, coach, sheet_id, week_number)
    plan_week = next(
        (w for w in (sheet.plan or {}).get("weeks") or [] if w.get("week_number") == week_number),
        None,
    )
    rows = session.exec(
        select(TrainingSetExecution).where(
            TrainingSetExecution.training_sheet_id == sheet_id,
            TrainingSetExecution.athlete_id == sheet.athlete_id,
            TrainingSetExecution.week_number == week_number,
        )
    ).all()
    by_key: dict = {}
    for r in rows:
        by_key.setdefault((r.day, r.exercise_name, r.series_index), []).append(r)

    now = datetime.now(timezone.utc)
    marked = 0
    days = 0
    for d in (plan_week or {}).get("days") or []:
        slug = d.get("day")
        if d.get("rest") or slug not in DAY_SLUGS:
            continue
        lpo = d.get("lpo_exercises") if isinstance(d.get("lpo_exercises"), list) else d.get("exercises") or []
        items = [(t.get("name"), 0, None) for t in d.get("technical") or []]
        for ex in [*lpo, *(d.get("accessories") or [])]:
            for i, s in enumerate(ex.get("series") or []):
                items.append((ex.get("name"), i, s.get("percent")))
        if not items:
            continue
        days += 1
        when = _date_of_day(week_start, slug)
        for name, index, percent in items:
            existing = by_key.get((slug, name, index), [])
            if any(r.status for r in existing):
                continue
            marked += 1
            if existing:
                existing[0].status = "fez"
                existing[0].marked_by_coach = True
                existing[0].updated_at = now
                session.add(existing[0])
            else:
                session.add(TrainingSetExecution(
                    athlete_id=sheet.athlete_id,
                    training_sheet_id=sheet_id,
                    week_number=week_number,
                    day=slug,
                    date_completed=when,
                    exercise_name=name,
                    series_index=index,
                    prescribed_percent=percent,
                    status="fez",
                    marked_by_coach=True,
                    created_at=now,
                    updated_at=now,
                ))
        done = session.exec(
            select(TrainingDayCompletion).where(
                TrainingDayCompletion.training_sheet_id == sheet_id,
                TrainingDayCompletion.athlete_id == sheet.athlete_id,
                TrainingDayCompletion.week_number == week_number,
                TrainingDayCompletion.day == slug,
            )
        ).first()
        if not done:
            session.add(TrainingDayCompletion(
                athlete_id=sheet.athlete_id,
                training_sheet_id=sheet_id,
                week_number=week_number,
                day=slug,
                date_completed=when,
            ))
    session.commit()
    return {"ok": True, "week_number": week_number, "days": days, "marked": marked}


@router.delete("/coach/training-sheets/{sheet_id}/weeks/{week_number}/mark-done")
def coach_undo_week_done(
    sheet_id: int,
    week_number: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    """Desfaz só o que a coach marcou. O que o atleta marcou continua."""
    sheet, week_start = _past_week(session, coach, sheet_id, week_number)
    rows = session.exec(
        select(TrainingSetExecution).where(
            TrainingSetExecution.training_sheet_id == sheet_id,
            TrainingSetExecution.athlete_id == sheet.athlete_id,
            TrainingSetExecution.week_number == week_number,
        )
    ).all()
    removed = 0
    touched = set()
    for r in rows:
        if not r.marked_by_coach:
            continue
        removed += 1
        touched.add(r.day)
        if r.used_kg is not None or r.note:
            r.status = None
            r.marked_by_coach = False
            session.add(r)
        else:
            session.delete(r)
    session.flush()
    for slug in touched:
        has_real = any(r.day == slug and r.status and not r.marked_by_coach for r in rows)
        if has_real:
            continue
        for c in session.exec(
            select(TrainingDayCompletion).where(
                TrainingDayCompletion.training_sheet_id == sheet_id,
                TrainingDayCompletion.athlete_id == sheet.athlete_id,
                TrainingDayCompletion.week_number == week_number,
                TrainingDayCompletion.day == slug,
                TrainingDayCompletion.date_completed == _date_of_day(week_start, slug),
            )
        ).all():
            session.delete(c)
    session.commit()
    return {"ok": True, "week_number": week_number, "removed": removed}


@router.get(
    "/coach/training-sheets/{sheet_id}/executions",
    response_model=List[SetExecutionOut],
)
def coach_list_sheet_executions(
    sheet_id: int,
    session: Session = Depends(get_session),
    coach: User = Depends(require_role("coach")),
):
    sheet = session.get(TrainingSheet, sheet_id)
    if not sheet:
        raise HTTPException(status_code=404, detail="Planilha não encontrada")
    if sheet.coach_id != coach.id:
        raise HTTPException(status_code=403, detail="Acesso negado a esta planilha")

    stmt = (
        select(TrainingSetExecution)
        .where(TrainingSetExecution.training_sheet_id == sheet_id)
        .order_by(
            TrainingSetExecution.date_completed.asc(),
            TrainingSetExecution.week_number.asc(),
        )
    )
    rows = session.exec(stmt).all()

    return [
        SetExecutionOut(
            id=r.id,
            athlete_id=r.athlete_id,
            training_sheet_id=r.training_sheet_id,
            week_number=r.week_number,
            day=r.day,
            date_completed=r.date_completed,
            exercise_name=r.exercise_name,
            series_index=r.series_index,
            prescribed_percent=r.prescribed_percent,
            prescribed_kg=r.prescribed_kg,
            used_kg=r.used_kg,
            diff_kg=r.diff_kg,
            status=r.status,
            note=r.note,
            marked_by_coach=bool(r.marked_by_coach),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]
