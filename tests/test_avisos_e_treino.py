"""Avisos no celular, lembretes das 9h/20h, PSE por exercício, 3 vídeos e fim do plano."""
from datetime import date

import pytest
from sqlmodel import select

import services.push as push
from models import AthletePlan, Payment, PushSubscription, TrainingSheet, WeeklyCheckin
from services import reminders


@pytest.fixture()
def sent(monkeypatch):
    """Finge o envio: guarda (endpoint, corpo) em vez de mandar pro navegador."""
    box = []
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(push, "send_push", lambda sub, payload: (box.append((sub.endpoint, payload)), 201)[1])
    return box


def _subscribe(client, endpoint="https://push.example/abc"):
    r = client.post("/push/subscribe", json={"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}})
    assert r.status_code == 200, r.text


def _sheet(session, athlete, coach):
    s = TrainingSheet(athlete_id=athlete.id, coach_id=coach.id, title="Ciclo", weeks=4, start_date=date(2026, 11, 30), end_date=date(2026, 12, 27))
    session.add(s)
    session.commit()
    session.refresh(s)
    return s


# ---------- Inscrição ----------
def test_inscricao_e_troca_de_conta(athlete_client, coach_client, session, athlete_user, coach_user):
    _subscribe(athlete_client)
    _subscribe(athlete_client)  # de novo: não duplica
    subs = session.exec(select(PushSubscription)).all()
    assert len(subs) == 1 and subs[0].user_id == athlete_user.id
    _subscribe(coach_client)  # o mesmo aparelho agora é da coach
    session.expire_all()
    assert session.exec(select(PushSubscription)).one().user_id == coach_user.id
    assert athlete_client.post("/push/subscribe", json={"endpoint": "http://x", "keys": {"p256dh": "k", "auth": "a"}}).status_code == 422


def test_chave_publica(client, monkeypatch):
    assert client.get("/push/public-key").json() == {"public_key": None, "enabled": False}
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    assert client.get("/push/public-key").json() == {"public_key": "pub", "enabled": True}


def test_aviso_sai_uma_vez_e_apaga_inscricao_morta(session, athlete_user, sent, monkeypatch):
    session.add(PushSubscription(user_id=athlete_user.id, endpoint="https://a", p256dh="k", auth="a"))
    session.add(PushSubscription(user_id=athlete_user.id, endpoint="https://morta", p256dh="k", auth="a"))
    session.commit()
    monkeypatch.setattr(push, "send_push", lambda sub, payload: (sent.append(sub.endpoint), 410 if "morta" in sub.endpoint else 201)[1])
    assert push.notify_user(session, athlete_user.id, "oi", kind="t", ref="1") == 1
    assert push.notify_user(session, athlete_user.id, "oi", kind="t", ref="1") == 0  # já foi
    assert [s.endpoint for s in session.exec(select(PushSubscription)).all()] == ["https://a"]


# ---------- Vídeo ----------
def test_aviso_de_correcao_e_tudo_certo(athlete_client, coach_client, sent):
    _subscribe(athlete_client)
    v1 = athlete_client.post("/athlete/videos", json={"exercise_name": "Snatch", "video_url": "https://v/1.mp4"}).json()["id"]
    v2 = athlete_client.post("/athlete/videos", json={"exercise_name": "Clean", "video_url": "https://v/2.mp4"}).json()["id"]
    coach_client.post(f"/coach/videos/{v1}/corrections", json={"corrections": [{"title": "Cotovelo"}]})
    coach_client.post(f"/coach/videos/{v2}/all-good", json={})
    bodies = [p["body"] for _, p in sent]
    assert bodies == [
        "🎥 Corrigi seu vídeo de Snatch! Corre lá ver os detalhes 👀",
        "✨ Vi seu Clean: tá lindo! Segue assim 💛",
    ]
    assert all(p["url"] == "/athlete-corrections" for _, p in sent)


def test_ate_3_videos_por_exercicio_no_treino(athlete_client, session, athlete_user, coach_user):
    s = _sheet(session, athlete_user, coach_user)
    body = {"exercise_name": "Snatch", "training_sheet_id": s.id, "week_number": 1, "day": "monday"}
    for i in range(3):
        assert athlete_client.post("/athlete/videos", json={**body, "video_url": f"https://v/{i}.mp4"}).status_code == 200
    r = athlete_client.post("/athlete/videos", json={**body, "exercise_name": " snatch ", "video_url": "https://v/4.mp4"})
    assert r.status_code == 400 and "3 vídeos" in r.json()["detail"]
    # outro exercício ou outro treino: liberado
    assert athlete_client.post("/athlete/videos", json={**body, "exercise_name": "Clean", "video_url": "https://v/5.mp4"}).status_code == 200
    assert athlete_client.post("/athlete/videos", json={**body, "day": "thursday", "video_url": "https://v/6.mp4"}).status_code == 200


# ---------- Lembretes das 9h ----------
def test_lembretes_de_pagamento_e_fim_do_plano(session, athlete_user, sent):
    session.add(PushSubscription(user_id=athlete_user.id, endpoint="https://a", p256dh="k", auth="a"))
    athlete_user.name = "Júlia Klabunde"
    athlete_user.vencimento = date(2026, 12, 10)
    session.add(athlete_user)
    session.add(AthletePlan(athlete_id=athlete_user.id, plan_name="Experience", months_total=6, monthly_price=250, start_date=date(2026, 7, 1)))
    session.commit()

    def manha(d):
        sent.clear()
        reminders.run_morning(session, d)
        return [p["body"] for _, p in sent]

    assert manha(date(2026, 12, 6)) == ["Faltam 26 dias pro fim do seu plano 🏋️‍♀️ Bora continuar evoluindo juntas?"]
    assert manha(date(2026, 12, 7)) == ["Oi, Júlia! 💛 Seu plano vence dia 10/12. Dá pra pagar no Pix rapidinho pelo app 😉"]
    assert manha(date(2026, 12, 8)) == []  # já avisou desse vencimento
    assert manha(date(2026, 12, 10)) == ["Hoje é o dia do nosso combinado 💸 O Pix tá lá na aba Eu!"]
    assert manha(date(2026, 12, 11)) == []
    assert manha(date(2026, 12, 12)) == [
        "Ei, Júlia, o pagamento ficou pra trás 🙈 Amanhã o treino dá uma pausa. Se já pagou, manda o comprovante no app!"
    ]
    # Mandou comprovante: para de cobrar.
    athlete_user.vencimento = date(2027, 1, 10)
    session.add(athlete_user)
    session.add(Payment(athlete_id=athlete_user.id, due_date=date(2027, 1, 10), status="enviado"))
    session.commit()
    assert manha(date(2027, 1, 9)) == []
    # Pago integral: sem cobrança.
    athlete_user.payment_mode = "integral"
    session.add(athlete_user)
    session.commit()
    assert manha(date(2027, 1, 10)) == []


def test_fim_do_plano_30_dias(session, athlete_user, sent):
    session.add(PushSubscription(user_id=athlete_user.id, endpoint="https://a", p256dh="k", auth="a"))
    session.add(AthletePlan(athlete_id=athlete_user.id, plan_name="Experience", months_total=6, monthly_price=250, start_date=date(2026, 10, 11)))
    session.commit()
    assert reminders.plan_end(session.exec(select(AthletePlan)).one()) == date(2027, 4, 11)
    reminders.run_morning(session, date(2027, 3, 11))  # 31 dias antes: ainda não
    assert sent == []
    reminders.run_morning(session, date(2027, 3, 12))
    assert [p["body"] for _, p in sent] == ["Faltam 30 dias pro fim do seu plano 🏋️‍♀️ Bora continuar evoluindo juntas?"]
    reminders.run_morning(session, date(2027, 3, 13))
    assert len(sent) == 1


# ---------- Lembrete das 20h ----------
def test_checkin_depois_lembra_as_20h(athlete_client, session, athlete_user, sent, monkeypatch):
    import routers.engagement as eng

    monkeypatch.setattr(eng, "today_br", lambda: date(2026, 11, 30))
    _subscribe(athlete_client)
    athlete_client.post("/athlete/checkins/later")
    athlete_client.post("/athlete/checkins/later")  # não duplica
    reminders.run_evening(session, date(2026, 11, 30))
    assert [p["body"] for _, p in sent] == ["E aí, Atleta? Ficou devendo o check-in da semana 😅 Leva 1 minutinho, prometo!"]
    assert sent[0][1]["url"] == "/athlete-checkin"
    # Quem respondeu não recebe.
    sent.clear()
    session.add(WeeklyCheckin(athlete_id=athlete_user.id, week_start=date(2026, 11, 30), kind="semanal", answers={}))
    session.commit()
    athlete_client.post("/athlete/checkins/later")
    reminders.run_evening(session, date(2026, 12, 1))
    assert sent == []


def test_agendador_precisa_do_segredo(client, monkeypatch):
    assert client.get("/cron/morning").status_code == 503
    monkeypatch.setenv("CRON_SECRET", "s3")
    assert client.get("/cron/morning").status_code == 401
    assert client.get("/cron/evening", headers={"Authorization": "Bearer errado"}).status_code == 401
    r = client.get("/cron/morning", headers={"Authorization": "Bearer s3"})
    assert r.status_code == 200 and "sent" in r.json()


# ---------- PSE ----------
def test_pse_por_exercicio(athlete_client, coach_client, session, athlete_user, coach_user):
    s = _sheet(session, athlete_user, coach_user)
    body = {"training_sheet_id": s.id, "week_number": 1, "day": "monday", "exercise_name": "Snatch"}
    assert athlete_client.put("/athlete/efforts", json={**body, "pse": 11}).status_code == 422
    assert athlete_client.put("/athlete/efforts", json={**body, "pse": 7}).json()["pse"] == 7
    assert athlete_client.put("/athlete/efforts", json={**body, "pse": 8}).json()["pse"] == 8  # troca
    rows = coach_client.get(f"/coach/training-sheets/{s.id}/efforts").json()
    assert [(r["exercise_name"], r["pse"]) for r in rows] == [("Snatch", 8)]
    assert athlete_client.get(f"/athlete/training-sheets/{s.id}/efforts").json()[0]["pse"] == 8
    athlete_client.put("/athlete/efforts", json={**body, "pse": None})
    assert athlete_client.get(f"/athlete/training-sheets/{s.id}/efforts").json() == []


def test_fim_do_plano_no_painel_da_coach(coach_client, session, athlete_user):
    session.add(AthletePlan(athlete_id=athlete_user.id, plan_name="Experience", months_total=6, monthly_price=250, start_date=date(2026, 10, 11)))
    session.commit()
    rows = coach_client.get("/coach/overview").json()["athletes"]
    assert rows[0]["plan_end"] == "2027-04-11"
