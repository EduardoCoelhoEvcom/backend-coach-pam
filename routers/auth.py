"""Rotas de autenticação: register, login, /me, /me/export, DELETE /me."""
import logging
import os
import secrets
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import EmailStr
from sqlmodel import Session, SQLModel, select

from config import ACCESS_TOKEN_EXPIRE_MINUTES, ALERT_EMAIL_TO
from db import get_session
from services.email import send_email
from services.notify import send_ntfy
from models import (
    AthleteExerciseRMHistory,
    AthletePlan,
    CoachNote,
    RefreshToken,
    InitialDiagnosis,
    MobilityCompletion,
    MobilityItem,
    TrainingGoal,
    VideoCorrection,
    VideoSubmission,
    WeeklyCheckin,
    TrainingDayCompletion,
    TrainingSetExecution,
    TrainingSheet,
)
from models.user import User, get_user_by_email
from rate_limit import limiter
from security import (
    create_access_token,
    get_current_user,
    get_password_hash,
    issue_refresh_token,
    revoke_all_user_tokens,
    revoke_refresh_token,
    verify_password,
    verify_refresh_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])


# ---------- Schemas ----------
class UserCreate(SQLModel):
    name: str
    email: EmailStr  # validação automática de formato de email
    password: str
    role: str
    coach_code: Optional[str] = None  # exigido só quando role == "coach"


class TokenResponse(SQLModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # segundos até o access expirar
    name: str
    role: str
    must_change_password: bool = False  # True = app deve forçar troca de senha


class RefreshRequest(SQLModel):
    refresh_token: str


class RefreshResponse(SQLModel):
    """Resposta do /auth/refresh: novo access + novo refresh (rotação)."""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LogoutRequest(SQLModel):
    refresh_token: str


class ForgotPasswordRequest(SQLModel):
    email: EmailStr


class SimpleMessageResponse(SQLModel):
    message: str


# ---------- Routes ----------
@router.post("/auth/register", response_model=TokenResponse)
@limiter.limit("5/hour")  # 5 cadastros por IP por hora — bloqueia spam
def register(
    request: Request,
    user_in: UserCreate,
    session: Session = Depends(get_session),
):
    name = (user_in.name or "").strip()
    email = (user_in.email or "").strip().lower()
    password = user_in.password or ""
    role_raw = (user_in.role or "athlete").strip().lower()

    if not name:
        raise HTTPException(status_code=400, detail="Nome é obrigatório.")
    if not email:
        raise HTTPException(status_code=400, detail="Email é obrigatório.")
    if len(password) < 6:
        raise HTTPException(
            status_code=400,
            detail="Senha precisa ter pelo menos 6 caracteres.",
        )

    if get_user_by_email(email, session):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email já cadastrado",
        )

    # Role final: athlete por padrão. Coach só com o código correto.
    final_role = "athlete"
    if role_raw == "coach":
        expected_code = (os.environ.get("COACH_REGISTER_CODE") or "ADMIN").strip()
        provided_code = (user_in.coach_code or "").strip()
        if provided_code != expected_code:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Código de coach inválido.",
            )
        final_role = "coach"

    # Atleta que se cadastra sozinho fica vinculado ao coach padrão
    # (DEFAULT_COACH_EMAIL, ou coach@pam.com). Sem isso ele não apareceria
    # para nenhum coach, já que cada coach só vê os próprios atletas.
    coach_id = None
    if final_role == "athlete":
        default_coach_email = (
            os.environ.get("DEFAULT_COACH_EMAIL") or "coach@pam.com"
        ).strip().lower()
        default_coach = get_user_by_email(default_coach_email, session)
        if default_coach and default_coach.role == "coach":
            coach_id = default_coach.id

    user = User(
        name=name,
        email=email,
        password_hash=get_password_hash(password),
        role=final_role,
        status_pagamento="ok",
        vencimento=date.today() + timedelta(days=30),
        coach_id=coach_id,
    )
    session.add(user)
    session.commit()
    session.refresh(user)

    access_token = create_access_token(
        data={"sub": user.id, "role": user.role},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    refresh_plain, _ = issue_refresh_token(user, session)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_plain,
        expires_in=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        name=user.name,
        role=user.role,
        must_change_password=user.must_change_password,
    )


@router.post("/auth/login", response_model=TokenResponse)
@limiter.limit("10/minute")  # 10 tentativas de login por IP por minuto
def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: Session = Depends(get_session),
):
    email = (form_data.username or "").strip().lower()
    user = get_user_by_email(email, session)

    if not user or not verify_password(form_data.password, user.password_hash):
        raise HTTPException(status_code=400, detail="Email ou senha inválidos")

    access_token = create_access_token(
        data={"sub": user.id, "role": user.role},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    refresh_plain, _ = issue_refresh_token(user, session)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_plain,
        expires_in=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        name=user.name,
        role=user.role,
        must_change_password=user.must_change_password,
    )


class ChangePasswordRequest(SQLModel):
    new_password: str


@router.post("/auth/change-password", response_model=SimpleMessageResponse)
def change_password(
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Troca a senha do usuário logado e desliga o flag must_change_password.

    Usado tanto quando a pessoa entra com a senha temporária (e o app força a
    troca) quanto numa troca normal de senha.
    """
    new_pw = body.new_password or ""
    if len(new_pw) < 8:
        raise HTTPException(
            status_code=400,
            detail="A senha precisa ter pelo menos 8 caracteres.",
        )
    if verify_password(new_pw, current_user.password_hash):
        raise HTTPException(
            status_code=400,
            detail="A senha nova precisa ser diferente da atual.",
        )

    current_user.password_hash = get_password_hash(new_pw)
    current_user.must_change_password = False
    session.add(current_user)
    session.commit()

    return SimpleMessageResponse(message="Senha alterada com sucesso.")


def _generate_temp_password(length: int = 8) -> str:
    """Senha temporária legível: letras (sem ambíguas) + dígitos."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


@router.post("/auth/forgot-password", response_model=SimpleMessageResponse)
@limiter.limit("5/hour")  # evita abuso/DoS no reset
def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    session: Session = Depends(get_session),
):
    """Fluxo de senha esquecida (com admin no meio).

    Gera uma senha temporária NOVA, troca a senha do usuário por ela e envia
    um e-mail para o admin (ALERT_EMAIL_TO) com nome + e-mail + senha temporária.
    O admin entra em contato e repassa a senha. A senha antiga é irreversível
    (hash), por isso é gerada uma nova.

    Resposta sempre genérica (não revela se o e-mail existe).
    """
    email = (body.email or "").strip().lower()
    user = get_user_by_email(email, session)

    generic = SimpleMessageResponse(
        message="Se este e-mail estiver cadastrado, o responsável foi avisado "
                "e vai entrar em contato para repassar uma nova senha."
    )

    if not user:
        return generic

    temp_password = _generate_temp_password()
    user.password_hash = get_password_hash(temp_password)
    user.must_change_password = True  # app força troca no próximo login
    session.add(user)
    # Invalida sessões antigas: a pessoa terá que entrar com a senha nova.
    # (revoke_all_user_tokens espera user_id, não o objeto User.)
    try:
        revoke_all_user_tokens(user.id, session)
    except Exception:  # noqa: BLE001
        pass
    session.commit()

    alert_body = (
        "Alguém pediu recuperação de senha no Coach PAM.\n\n"
        f"Nome: {user.name}\n"
        f"E-mail: {user.email}\n"
        f"Perfil: {user.role}\n\n"
        f"Senha temporária: {temp_password}\n\n"
        "Repasse essa senha para a pessoa. Ela vai ser forçada a trocar "
        "no próximo login."
    )

    # Tenta ntfy (push no celular) e e-mail. Qualquer um que esteja
    # configurado já basta — se os dois estiverem, manda nos dois.
    send_ntfy(
        title=f"Coach PAM: senha esquecida ({user.name})",
        body=alert_body,
        priority="high",
        tags="key,warning",
    )
    send_email(
        to=ALERT_EMAIL_TO,
        subject=f"[Coach PAM] Senha esquecida — {user.name}",
        body=alert_body,
    )

    return generic


@router.post("/auth/refresh", response_model=RefreshResponse)
@limiter.limit("60/minute")  # generoso — app pode renovar várias vezes em sessão
def refresh(
    request: Request,
    body: RefreshRequest,
    session: Session = Depends(get_session),
):
    """Rotação de refresh token: valida o atual, revoga, e emite novo par.

    Cliente deve substituir os dois tokens (access + refresh) pelos retornados.
    """
    user = verify_refresh_token(body.refresh_token, session)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Refresh token inválido ou expirado.",
        )

    # Revoga o atual (token rotation — defesa contra reuso/replay).
    revoke_refresh_token(body.refresh_token, session)

    # Emite par novo.
    access_token = create_access_token(
        data={"sub": user.id, "role": user.role},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    new_refresh, _ = issue_refresh_token(user, session)

    return RefreshResponse(
        access_token=access_token,
        refresh_token=new_refresh,
        expires_in=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/auth/logout")
def logout(
    body: LogoutRequest,
    session: Session = Depends(get_session),
):
    """Revoga o refresh token enviado (logout do device atual).

    Não exige access token — assim o cliente consegue deslogar mesmo se o
    access já tiver expirado. Não falha se o token já não existe.
    """
    revoke_refresh_token(body.refresh_token, session)
    return {"ok": True}


@router.post("/auth/logout-all")
def logout_all(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Revoga TODOS os refresh tokens do usuário logado.
    Útil quando o usuário suspeita que sua conta foi comprometida."""
    n = revoke_all_user_tokens(current_user.id, session)
    return {"ok": True, "revoked": n}


@router.get("/me")
def read_me(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
        "role": current_user.role,
        "status_pagamento": current_user.status_pagamento,
    }


# ============================================================
# LGPD: direito de exportar e deletar dados pessoais
# ============================================================
class ConfirmPasswordRequest(SQLModel):
    """Body de DELETE /me — exige re-confirmação de senha."""
    password: str


@router.get("/me/export")
def export_my_data(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Direito de portabilidade (LGPD art. 18 V).

    Retorna em JSON tudo que o sistema guarda sobre o usuário logado.
    Útil pra ele baixar/migrar antes de pedir exclusão.
    """
    user_id = current_user.id

    sheets = session.exec(
        select(TrainingSheet).where(
            (TrainingSheet.athlete_id == user_id)
            | (TrainingSheet.coach_id == user_id)
        )
    ).all()

    completions = session.exec(
        select(TrainingDayCompletion).where(
            TrainingDayCompletion.athlete_id == user_id
        )
    ).all()

    executions = session.exec(
        select(TrainingSetExecution).where(
            TrainingSetExecution.athlete_id == user_id
        )
    ).all()

    rms = session.exec(
        select(AthleteExerciseRMHistory).where(
            AthleteExerciseRMHistory.athlete_id == user_id
        )
    ).all()

    return {
        "user": {
            "id": current_user.id,
            "name": current_user.name,
            "email": current_user.email,
            "role": current_user.role,
            "status_pagamento": current_user.status_pagamento,
            "vencimento": (
                current_user.vencimento.isoformat()
                if current_user.vencimento
                else None
            ),
            "created_at": current_user.created_at.isoformat(),
        },
        "training_sheets": [s.model_dump(mode="json") for s in sheets],
        "training_day_completions": [
            c.model_dump(mode="json") for c in completions
        ],
        "training_set_executions": [
            e.model_dump(mode="json") for e in executions
        ],
        "rm_history": [r.model_dump(mode="json") for r in rms],
        **_feedback_export(session, user_id),
    }


def _feedback_export(session: Session, user_id: int) -> dict:
    checkins = session.exec(
        select(WeeklyCheckin).where(WeeklyCheckin.athlete_id == user_id)
    ).all()
    videos = session.exec(
        select(VideoSubmission).where(VideoSubmission.athlete_id == user_id)
    ).all()
    corrections = session.exec(
        select(VideoCorrection).where(
            VideoCorrection.submission_id.in_([v.id for v in videos] or [-1])
        )
    ).all()
    plan = session.exec(
        select(AthletePlan).where(AthletePlan.athlete_id == user_id)
    ).first()
    return {
        "checkins": [c.model_dump(mode="json") for c in checkins],
        "videos": [v.model_dump(mode="json") for v in videos],
        "video_corrections": [c.model_dump(mode="json") for c in corrections],
        "plan": plan.model_dump(mode="json") if plan else None,
        **_coaching_export(session, user_id),
    }


def _coaching_export(session: Session, user_id: int) -> dict:
    mobility = session.exec(
        select(MobilityItem).where(MobilityItem.athlete_id == user_id)
    ).all()
    mobility_done = session.exec(
        select(MobilityCompletion).where(MobilityCompletion.athlete_id == user_id)
    ).all()
    diagnosis = session.exec(
        select(InitialDiagnosis).where(InitialDiagnosis.athlete_id == user_id)
    ).first()
    goal = session.exec(
        select(TrainingGoal).where(TrainingGoal.athlete_id == user_id)
    ).first()
    return {
        "mobility": [m.model_dump(mode="json") for m in mobility],
        "mobility_done": [m.model_dump(mode="json") for m in mobility_done],
        "diagnosis": diagnosis.model_dump(mode="json") if diagnosis else None,
        "goal": goal.model_dump(mode="json") if goal else None,
    }


def _delete_feedback_data(session: Session, user_id: int) -> None:
    """Apaga check-ins, vídeos/correções e plano do atleta.

    Se quem sai é a coach, só desvincula (coach_id=None) os registros dos
    atletas dela — o dado é do atleta, não da coach.
    """
    videos = session.exec(
        select(VideoSubmission).where(VideoSubmission.athlete_id == user_id)
    ).all()
    ids = [v.id for v in videos]
    for row in session.exec(
        select(VideoCorrection).where(VideoCorrection.submission_id.in_(ids or [-1]))
    ).all():
        session.delete(row)
    for v in videos:
        v.compare_to_id = None
        session.add(v)
    session.flush()
    for v in videos:
        session.delete(v)
    for row in session.exec(
        select(WeeklyCheckin).where(WeeklyCheckin.athlete_id == user_id)
    ).all():
        session.delete(row)
    for row in session.exec(
        select(AthletePlan).where(AthletePlan.athlete_id == user_id)
    ).all():
        session.delete(row)
    # Mobilidade (marcações antes dos itens) e diagnóstico do atleta.
    items = session.exec(
        select(MobilityItem).where(MobilityItem.athlete_id == user_id)
    ).all()
    for row in session.exec(
        select(MobilityCompletion).where(
            (MobilityCompletion.athlete_id == user_id)
            | MobilityCompletion.item_id.in_([i.id for i in items] or [-1])
        )
    ).all():
        session.delete(row)
    session.flush()
    for row in items:
        session.delete(row)
    # Notas privadas da coach sobre o atleta (ou escritas pela coach que sai).
    for row in session.exec(
        select(CoachNote).where((CoachNote.athlete_id == user_id) | (CoachNote.coach_id == user_id))
    ).all():
        session.delete(row)
    for model in (InitialDiagnosis, TrainingGoal):
        for row in session.exec(select(model).where(model.athlete_id == user_id)).all():
            session.delete(row)
    for model in (WeeklyCheckin, VideoSubmission, MobilityItem, InitialDiagnosis, TrainingGoal):
        for row in session.exec(select(model).where(model.coach_id == user_id)).all():
            row.coach_id = None
            session.add(row)
    session.flush()


@router.delete("/me")
def delete_my_account(
    body: ConfirmPasswordRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Direito de eliminação (LGPD art. 18 VI).

    Apaga o usuário e TODOS os dados associados.
    Operação irreversível — exige re-confirmação de senha.
    """
    if not verify_password(body.password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Senha incorreta.")

    user_id = current_user.id
    delete_user_and_data(session, current_user)

    logger.info("user_deleted_self", extra={"user_id": user_id})

    return {"ok": True, "message": "Conta e dados removidos."}


def delete_user_and_data(session: Session, user: User) -> None:
    """Apaga o usuário e todos os dados dele. Irreversível."""
    user_id = user.id

    # Apaga em ordem (filhos antes de pais pra não violar FK).
    _delete_feedback_data(session, user_id)
    for row in session.exec(select(RefreshToken).where(RefreshToken.user_id == user_id)).all():
        session.delete(row)
    for row in session.exec(
        select(TrainingSetExecution).where(
            TrainingSetExecution.athlete_id == user_id
        )
    ).all():
        session.delete(row)

    for row in session.exec(
        select(TrainingDayCompletion).where(
            TrainingDayCompletion.athlete_id == user_id
        )
    ).all():
        session.delete(row)

    for row in session.exec(
        select(AthleteExerciseRMHistory).where(
            AthleteExerciseRMHistory.athlete_id == user_id
        )
    ).all():
        session.delete(row)

    for row in session.exec(
        select(TrainingSheet).where(
            (TrainingSheet.athlete_id == user_id)
            | (TrainingSheet.coach_id == user_id)
        )
    ).all():
        session.delete(row)

    session.flush()
    session.delete(user)
    session.commit()
