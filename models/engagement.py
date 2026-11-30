"""Avisos no celular (web push), lembretes e PSE por exercício.

Tabelas NOVAS (create_all cria sozinho no deploy).
"""
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import Column, String, UniqueConstraint
from sqlmodel import Field, SQLModel


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PushSubscription(SQLModel, table=True):
    """Um navegador/celular que aceitou receber avisos (Web Push)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    endpoint: str = Field(sa_column=Column(String, unique=True, nullable=False))
    p256dh: str
    auth: str
    user_agent: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)


class NotificationLog(SQLModel, table=True):
    """Aviso já mandado: o mesmo aviso (tipo + referência) não sai duas vezes."""
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    kind: str
    ref: str
    sent_at: datetime = Field(default_factory=_utc_now)

    __table_args__ = (UniqueConstraint("user_id", "kind", "ref", name="uq_notification_once"),)


class CheckinPostpone(SQLModel, table=True):
    """O atleta tocou em "Responder depois" no check-in neste dia."""
    id: Optional[int] = Field(default=None, primary_key=True)
    athlete_id: int = Field(foreign_key="user.id", index=True)
    day: date = Field(index=True)
    created_at: datetime = Field(default_factory=_utc_now)

    __table_args__ = (UniqueConstraint("athlete_id", "day", name="uq_checkin_postpone_day"),)


class ExerciseEffort(SQLModel, table=True):
    """PSE (esforço de 1 a 10) que o atleta deu pra um exercício num treino."""
    id: Optional[int] = Field(default=None, primary_key=True)
    athlete_id: int = Field(foreign_key="user.id", index=True)
    training_sheet_id: int = Field(foreign_key="trainingsheet.id", index=True)
    week_number: int
    day: str
    exercise_name: str
    pse: int
    updated_at: datetime = Field(default_factory=_utc_now)

    __table_args__ = (
        UniqueConstraint("athlete_id", "training_sheet_id", "week_number", "day", "exercise_name", name="uq_effort_exercise"),
    )
