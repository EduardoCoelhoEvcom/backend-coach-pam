"""Mensagens da coach pro celular do atleta (textos aprovados pela Pâmela).

Dois horários por dia (horário de Brasília), chamados pelo agendador do servidor:
  - 9h  (run_morning): pagamento (3 dias antes, no dia, 2 dias de atraso), fim do plano (30 dias antes)
          e treino novo (no dia em que a planilha começa)
  - 20h (run_evening): check-in que ficou pra depois
Os avisos de correção de vídeo saem na hora, quando a coach envia.
"""
import calendar
from datetime import date
from typing import Dict, Optional

from sqlmodel import Session, select

from models import AthletePlan, CheckinPostpone, Payment, TrainingSheet, User, WeeklyCheckin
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


def msg_new_training(name: str, first_sheet: bool) -> tuple:
    """(título, texto) do aviso de treino novo."""
    if first_sheet:
        return (
            "Seu primeiro treino chegou! 💛",
            f"Oi, {first_name(name)}! Que alegria ter você no time! Seu treino já está no app, "
            "montadinho com carinho pra você. É só abrir e começar. Bora juntos? 🏋️",
        )
    return (
        "Treino novo te esperando! ✨",
        f"Oi, {first_name(name)}! Sua nova fase de treino já está no app. "
        "Bora continuar evoluindo juntos? Bora Bora💪",
    )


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
    sent = {"due_soon": 0, "due_today": 0, "late": 0, "plan_end": 0, "new_sheet": 0}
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
    # Treino novo: planilhas que começam hoje.
    for sheet in session.exec(select(TrainingSheet).where(TrainingSheet.start_date == today)).all():
        sent["new_sheet"] += bool(notify_new_sheet(session, sheet, today))
    return sent


def _has_training(sheet: TrainingSheet) -> bool:
    for w in (sheet.plan or {}).get("weeks") or []:
        for d in w.get("days") or []:
            if not d.get("rest") and (d.get("lpo_exercises") or d.get("exercises") or d.get("technical") or d.get("accessories")):
                return True
    return False


def notify_new_sheet(session: Session, sheet: TrainingSheet, today: date) -> int:
    """Avisa o atleta que a planilha nova está no app (uma vez por planilha).

    Sai no dia em que a planilha começa. Se a coach salvar uma planilha que já
    começou (até 6 dias atrás), sai na hora. Planilha vazia ou futura: espera.
    """
    if not sheet.id or not sheet.start_date or not _has_training(sheet):
        return 0
    if not (0 <= (today - sheet.start_date).days <= 6):
        return 0
    a = session.get(User, sheet.athlete_id)
    if not a:
        return 0
    earlier = session.exec(
        select(TrainingSheet.id).where(
            TrainingSheet.athlete_id == a.id,
            TrainingSheet.id != sheet.id,
            TrainingSheet.start_date <= sheet.start_date,
        )
    ).first()
    title, body = msg_new_training(a.name, first_sheet=earlier is None)
    return notify_user(session, a.id, body, "/", "new_sheet", str(sheet.id), title=title)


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
