"""Vídeo de treino feito (até 1 semana depois), zoom da correção e carga do vídeo."""
from datetime import date

import routers.feedback as fb
from models import TrainingSetExecution, TrainingSheet


def _sheet(session, athlete_user, coach_user):
    s = TrainingSheet(athlete_id=athlete_user.id, coach_id=coach_user.id, title="Ciclo", weeks=4,
                      start_date=date(2026, 12, 7), end_date=date(2027, 1, 3), plan={"weeks": []})
    session.add(s)
    session.commit()
    return s


def _done(session, athlete_user, sheet, on):
    session.add(TrainingSetExecution(athlete_id=athlete_user.id, training_sheet_id=sheet.id, week_number=1,
                                     day="monday", exercise_name="Snatch", series_index=0, status="fez",
                                     date_completed=on))
    session.commit()


def _send(athlete_client, sheet, name="Snatch"):
    return athlete_client.post("/athlete/videos", json={
        "exercise_name": name, "video_url": "https://v/1.mp4",
        "training_sheet_id": sheet.id, "week_number": 1, "day": "monday",
    })


def test_video_de_treino_feito_ate_uma_semana(athlete_client, session, athlete_user, coach_user, monkeypatch):
    sheet = _sheet(session, athlete_user, coach_user)
    _done(session, athlete_user, sheet, date(2026, 12, 7))
    monkeypatch.setattr(fb, "today_br", lambda: date(2026, 12, 14))  # 7 dias depois: ainda pode
    assert _send(athlete_client, sheet).status_code == 200
    monkeypatch.setattr(fb, "today_br", lambda: date(2026, 12, 15))  # 8 dias: prazo acabou
    r = _send(athlete_client, sheet, "Clean")
    assert r.status_code == 400 and "prazo" in r.json()["detail"]


def test_video_sem_treino_marcado_nao_tem_prazo(athlete_client, session, athlete_user, coach_user, monkeypatch):
    sheet = _sheet(session, athlete_user, coach_user)
    monkeypatch.setattr(fb, "today_br", lambda: date(2027, 2, 1))
    assert _send(athlete_client, sheet).status_code == 200


def test_correcao_guarda_zoom_e_carga(athlete_client, coach_client):
    vid = athlete_client.post("/athlete/videos", json={"exercise_name": "Snatch", "video_url": "https://v/1.mp4"}).json()["id"]
    r = coach_client.post(f"/coach/videos/{vid}/corrections", json={
        "load_label": "  62,5 kg · 75%  ",
        "corrections": [
            {"title": "Cotovelo", "timestamp_sec": 1.2, "zoom": {"z": 2, "cx": 0.3, "cy": 1.7},
             "drawing": [{"t": "line", "c": "#3DDC84", "p": [[0.1, 0.1], [0.2, 0.2]]}]},
            {"title": "Pés", "timestamp_sec": 2, "zoom": {"z": 1, "cx": 0.5, "cy": 0.5}},
        ],
    })
    assert r.status_code == 200
    out = r.json()
    assert out["load_label"] == "62,5 kg · 75%"
    by = {c["title"]: c for c in out["corrections"]}
    assert by["Cotovelo"]["zoom"] == {"z": 2.0, "cx": 0.3, "cy": 1.0}
    assert by["Cotovelo"]["drawing"][0]["c"] == "#3DDC84"
    assert by["Pés"]["zoom"] is None  # 1x = sem zoom
    mine = athlete_client.get("/athlete/videos").json()
    assert mine[0]["load_label"] == "62,5 kg · 75%" and any(c["zoom"] for c in mine[0]["corrections"])
