"""Contexto do vídeo na correção (dia, planilha, WhatsApp, cargas) e aviso de treino novo."""
from datetime import date, datetime

import pytest

import routers.coach as coach_router
import services.push as push
from models import (
    AthleteExerciseRMHistory,
    Exercise,
    ExerciseCategory,
    PushSubscription,
    TrainingSetExecution,
    TrainingSheet,
)
from services import reminders


@pytest.fixture()
def sent(monkeypatch):
    box = []
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(push, "send_push", lambda sub, payload: (box.append(payload), 201)[1])
    return box


def _day(day, lpo=None, technical=None):
    return {"day": day, "rest": False, "coach_notes": "", "technical": technical or [],
            "lpo_exercises": lpo or [], "accessories": []}


# ---------- Contexto do vídeo ----------
def test_contexto_do_video_com_cargas(athlete_client, coach_client, session, athlete_user, coach_user):
    athlete_user.name = "Marison Ferreira"
    athlete_user.whatsapp = "+55 42 99999-0000"
    session.add(athlete_user)
    cat = ExerciseCategory(type="lpo", name="Snatch")
    session.add(cat)
    session.commit()
    snatch = Exercise(category_id=cat.id, name="Snatch", type="lpo")
    session.add(snatch)
    session.commit()
    hang = Exercise(category_id=cat.id, name="Hang Snatch", type="lpo", rm_source_exercise_id=snatch.id)
    session.add(hang)
    session.add(AthleteExerciseRMHistory(athlete_id=athlete_user.id, exercise_id=snatch.id, rm_value=90,
                                         effective_date=datetime(2026, 11, 1)))
    session.commit()
    # Começa num sábado: a quarta da semana 2 cai em 16/12.
    sheet = TrainingSheet(
        athlete_id=athlete_user.id, coach_id=coach_user.id, title="Marison · Ciclo 2", weeks=4,
        start_date=date(2026, 12, 5), end_date=date(2027, 1, 1),
        plan={"weeks": [{"week_number": 2, "days": [_day("wednesday", lpo=[
            {"name": "Hang Snatch com pausa", "exercise_id": hang.id,
             "series": [{"reps": 3, "percent": 70}, {"reps": 3, "percent": 75}, {"reps": 2, "percent": ""}]},
        ])]}]},
    )
    session.add(sheet)
    session.commit()
    vid = athlete_client.post("/athlete/videos", json={
        "exercise_name": "hang snatch com  pausa", "video_url": "https://v/1.mp4",
        "training_sheet_id": sheet.id, "week_number": 2, "day": "wednesday",
    }).json()["id"]

    ctx = coach_client.get(f"/coach/videos/{vid}/context").json()
    assert ctx["athlete_first_name"] == "Marison"
    assert ctx["athlete_whatsapp"] == "+55 42 99999-0000"
    assert ctx["sheet_title"] == "Marison · Ciclo 2"
    assert ctx["day_date"] == "2026-12-16"
    assert [(l["series"], l["reps"], l["kg"], l["source"]) for l in ctx["loads"]] == [
        (1, 3, 63.0, "prescrito"), (2, 3, 67.5, "prescrito"), (3, 2, None, "prescrito"),
    ]

    # O aluno anotou a carga da 2ª série: ela vale mais que a prescrita.
    session.add(TrainingSetExecution(athlete_id=athlete_user.id, training_sheet_id=sheet.id, week_number=2,
                                     day="wednesday", exercise_name="Hang Snatch com pausa", series_index=1,
                                     used_kg=70))
    session.commit()
    loads = coach_client.get(f"/coach/videos/{vid}/context").json()["loads"]
    assert loads[1]["kg"] == 70 and loads[1]["source"] == "registrado"


def test_contexto_de_video_sem_planilha_e_de_outra_coach(athlete_client, coach_client, client, session):
    from tests.conftest import _make_user, _token_for

    vid = athlete_client.post("/athlete/videos", json={"exercise_name": "Snatch", "video_url": "https://v/1.mp4"}).json()["id"]
    ctx = coach_client.get(f"/coach/videos/{vid}/context").json()
    assert ctx["sheet_title"] is None and ctx["loads"] == [] and ctx["day_date"] is None
    outra = _make_user(session, name="Outra", email="outra@test.com", role="coach")
    r = client.get(f"/coach/videos/{vid}/context", headers={"Authorization": f"Bearer {_token_for(outra)}"})
    assert r.status_code == 404


# ---------- Aviso de treino novo ----------
def test_treino_novo_primeira_e_proxima_planilha(coach_client, session, athlete_user, sent, monkeypatch):
    athlete_user.name = "Júlia Klabunde"
    session.add(athlete_user)
    session.add(PushSubscription(user_id=athlete_user.id, endpoint="https://a", p256dh="k", auth="a"))
    session.commit()
    monkeypatch.setattr(coach_router, "today_br", lambda: date(2026, 12, 7))
    plan = {"weeks": [{"week_number": 1, "days": [_day("monday", technical=[
        {"name": "Sotts Press", "prescription": "2x6"}])]}]}

    def criar(start):
        sid = coach_client.post("/coach/training-sheets", json={
            "athlete_id": athlete_user.id, "title": "Ciclo", "weeks": 4, "same_weeks": False, "start_date": start,
        }).json()["id"]
        assert sent == []  # planilha vazia: ainda não avisa
        assert coach_client.put(f"/coach/training-sheets/{sid}/plan", json={"plan": plan}).status_code == 200
        return sid

    # Primeira planilha, começando hoje: avisa na hora, com o texto de boas-vindas.
    criar("2026-12-07")
    assert [(p["title"], p["body"]) for p in sent] == [(
        "Seu primeiro treino chegou! 💛",
        "Oi, Júlia! Que alegria ter você no time! Seu treino já está no app, montadinho com carinho pra você. "
        "É só abrir e começar. Bora juntos? 🏋️",
    )]
    sent.clear()

    # Salvar de novo a mesma planilha não repete o aviso.
    sid = session.exec(__import__("sqlmodel").select(TrainingSheet.id)).first()
    coach_client.put(f"/coach/training-sheets/{sid}/plan", json={"plan": plan})
    assert sent == []

    # Próxima planilha, começando no futuro: só no dia, às 9h.
    nova = criar("2027-01-04")
    assert sent == []
    reminders.run_morning(session, date(2027, 1, 3))
    assert sent == []
    reminders.run_morning(session, date(2027, 1, 4))
    assert [(p["title"], p["body"]) for p in sent] == [(
        "Treino novo te esperando! ✨",
        "Oi, Júlia! Sua nova fase de treino já está no app. Bora continuar evoluindo juntos? Bora Bora💪",
    )]
    assert sent[0]["tag"] == f"new_sheet:{nova}"
    sent.clear()
    reminders.run_morning(session, date(2027, 1, 4))
    assert sent == []
