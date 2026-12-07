"""A semana da planilha vira sempre na segunda; a coach pode liberar a próxima antes."""
from datetime import date

import routers.coach_overview as overview
from models import TrainingSheet
from services.training_plan import compute_end_date, current_week, week_anchor, week_start


def test_semana_vira_na_segunda():
    # Ismael: começou na terça 01/12 -> semana 1 é a de 30/11, semana 2 abre segunda 07/12.
    tue = date(2026, 12, 1)
    assert week_anchor(tue) == date(2026, 11, 30)
    assert current_week(tue, 4, date(2026, 12, 6)) == 1
    assert current_week(tue, 4, date(2026, 12, 7)) == 2
    assert week_start(tue, 2) == date(2026, 12, 7)
    assert compute_end_date(tue, 4) == date(2026, 12, 27)
    # Começou na segunda: igual a antes.
    assert current_week(date(2026, 12, 7), 4, date(2026, 12, 13)) == 1
    assert current_week(date(2026, 12, 7), 4, date(2026, 12, 14)) == 2
    # Começou no sábado: a semana 1 é a que vem (não perde os treinos).
    sat = date(2026, 12, 5)
    assert week_anchor(sat) == date(2026, 12, 7)
    assert current_week(sat, 4, date(2026, 12, 6)) == 1
    assert current_week(sat, 4, date(2026, 12, 13)) == 1
    assert current_week(sat, 4, date(2026, 12, 14)) == 2
    # Antes de começar / depois do fim.
    assert current_week(tue, 4, date(2026, 11, 30)) == 0
    assert current_week(tue, 4, date(2027, 3, 1)) == 4


def test_coach_libera_antes(coach_client, session, athlete_user, coach_user, monkeypatch):
    s = TrainingSheet(athlete_id=athlete_user.id, coach_id=coach_user.id, title="Ciclo", weeks=4,
                      start_date=date(2026, 12, 1), end_date=date(2026, 12, 27))
    session.add(s)
    session.commit()
    assert current_week(s.start_date, 4, date(2026, 12, 3), 2) == 2

    r = coach_client.post(f"/coach/training-sheets/{s.id}/unlock-week", json={"week_number": 2})
    assert r.status_code == 200 and r.json()["unlocked_week"] == 2
    assert coach_client.get(f"/coach/training-sheets/{s.id}").json()["unlocked_week"] == 2
    assert coach_client.post(f"/coach/training-sheets/{s.id}/unlock-week", json={"week_number": 9}).status_code == 422

    monkeypatch.setattr(overview, "today_br", lambda: date(2026, 12, 3))
    rows = coach_client.get("/coach/overview").json()
    mine = [a for a in (rows["athletes"] if isinstance(rows, dict) else rows) if a["id"] == athlete_user.id][0]
    assert mine["sheet"]["current_week"] == 2

    # Desfazer: volta a seguir o calendário.
    assert coach_client.post(f"/coach/training-sheets/{s.id}/unlock-week", json={"week_number": None}).json()["unlocked_week"] is None
