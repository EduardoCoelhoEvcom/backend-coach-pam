"""Mensagens da coach pro celular do atleta (textos aprovados pela Pâmela).

Dois horários por dia (horário de Brasília), chamados pelo agendador do servidor:
  - 9h  (run_morning): pagamento (3 dias antes, no dia, 2 dias de atraso) e fim do plano (30 dias antes)
  - 20h (run_evening): check-in que ficou pra depois
Os avisos de correção de vídeo saem na hora, quando a coach envia.
"""
import calendar
from datetime import date
from typing import Dict, Optional

from sqlmodel import Session, select

from models import AthletePlan, CheckinPostpone, Payment, User, WeeklyCheckin
from services.push import notify_user


def first_name(name: Optional[str]) -> str:
    return (name or "").split(" ")[0] or "atleta"


def ddmm(d: date) -> str:
    return d.strftime("%d/%m")


# ---------- Textos ----------
def msg_correction(exercise: str) -> str:
    return f"🎥 Corrigi seu vídeo de {exercise}! Corre lá ver os detalhes 👀"


def msg_all_good(exercise: str) -> str:
    return f"✨ Vi seu {exercise}: tá lindo! Segue assim 💛"


def msg_due_soon(name: str, due: date) -> str:
    return f"Oi, {first_name(name)}! 💛 Seu plano vence dia {ddmm(due)}. Dá pra pagar no Pix rapidinho pelo app 😉"


def msg_due_today() -> str:
    return "Hoje é o dia do nosso combinado 💸 O Pix tá lá na aba Eu!"


def msg_late(name: str) -> str:
    return (
        f"Ei, {first_name(name)}, o pagamento ficou pra trás 🙈 Amanhã o treino dá uma pausa. "
        "Se já pagou, manda o comprovante no app!"
    )


def msg_checkin_later(name: str) -> str:
    return f"E aí, {first_name(name)}? Ficou devendo o check-in da semana 😅 Leva 1 minutinho, prometo!"


def msg_plan_end(days: int) -> str:
    return f"Faltam {days} dias pro fim do seu plano 🏋️‍♀️ Bora continuar evoluindo juntos?"


# ---------- Regras ----------
PLAN_END_WARN_DAYS = 30


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def plan_end(plan: Optional[AthletePlan]) -> Optional[date]:
    """Fim do plano (início + meses). Avulso / sem duração: None."""
    if not plan or not plan.months_total:
        return None
    return add_months(plan.start_date, plan.months_total)


def _monday(d: date) -> date:
    from datetime import timedelta

    return d - timedelta(days=d.weekday())


def run_morning(session: Session, today: date) -> Dict[str, int]:
    sent = {"due_soon": 0, "due_today": 0, "late": 0, "plan_end": 0}
    athletes = session.exec(select(User).where(User.role == "athlete", User.coach_id.is_not(None))).all()
    for a in athletes:
        # Pagamento (só mensal e sem comprovante esperando a coach).
        if (a.payment_mode or "mensal") == "mensal" and a.vencimento:
            pending = session.exec(
                select(Payment.id).where(Payment.athlete_id == a.id, Payment.status == "enviado")
            ).first()
            if not pending:
                days = (a.vencimento - today).days
                due = a.vencimento.isoformat()
                if 1 <= days <= 3:
                    sent["due_soon"] += bool(notify_user(session, a.id, msg_due_soon(a.name, a.vencimento), "/eu", "due_soon", due))
                elif days == 0:
                    sent["due_today"] += bool(notify_user(session, a.id, msg_due_today(), "/eu", "due_today", due))
                elif days == -2:
                    sent["late"] += bool(notify_user(session, a.id, msg_late(a.name), "/eu", "late", due))
        # Fim do plano (30 dias antes, uma vez só).
        plan = session.exec(select(AthletePlan).where(AthletePlan.athlete_id == a.id)).first()
        end = plan_end(plan)
        if end:
            left = (end - today).days
            if 1 <= left <= PLAN_END_WARN_DAYS:
                sent["plan_end"] += bool(notify_user(session, a.id, msg_plan_end(left), "/eu", "plan_end", end.isoformat()))
    return sent


def run_evening(session: Session, today: date) -> Dict[str, int]:
    sent = {"checkin_later": 0}
    week = _monday(today)
    rows = session.exec(select(CheckinPostpone).where(CheckinPostpone.day == today)).all()
    for row in rows:
        done = session.exec(
            select(WeeklyCheckin.id).where(WeeklyCheckin.athlete_id == row.athlete_id, WeeklyCheckin.week_start == week)
        ).first()
        if done:
            continue
        a = session.get(User, row.athlete_id)
        if not a:
            continue
        sent["checkin_later"] += bool(
            notify_user(session, a.id, msg_checkin_later(a.name), "/athlete-checkin", "checkin_later", today.isoformat())
        )
    return sent
