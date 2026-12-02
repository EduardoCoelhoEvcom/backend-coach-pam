"""Biblioteca (editar/apagar), links do Google Planilhas e total do mês."""
import csv
import io
from datetime import date, datetime, timezone

import pytest

import routers.payments as pay
from models import AthletePlan, MobilityLibraryItem, Payment


# ---------- Biblioteca ----------
def _novo(coach_client, name="KTB press", joint="Jerk", kind="aquecimento", **extra):
    r = coach_client.post("/coach/mobility-library", json={"name": name, "joint": joint, "kind": kind, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_editar_item_da_biblioteca(coach_client):
    item = _novo(coach_client, "ktb press in split distance")
    _novo(coach_client, "Split Jerk footwork")
    r = coach_client.patch(f"/coach/mobility-library/{item['id']}", json={
        "name": "KTB Press in split distance", "video_url": "https://youtu.be/x", "default_dose": "6/6", "joint": "Jerk",
    })
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["video_url"], r.json()["default_dose"]) == ("KTB Press in split distance", "https://youtu.be/x", "6/6")
    # nome repetido (sem ligar pra maiúsculas) não pode
    assert coach_client.patch(f"/coach/mobility-library/{item['id']}", json={"name": "split jerk FOOTWORK"}).status_code == 409
    assert coach_client.patch(f"/coach/mobility-library/{item['id']}", json={"joint": "Tornozelo"}).status_code == 422
    assert coach_client.patch(f"/coach/mobility-library/{item['id']}", json={"video_url": "youtube"}).status_code == 422


def test_apagar_e_cadastrar_de_novo(coach_client):
    item = _novo(coach_client, "Sots Press", "Snatch")
    assert coach_client.delete(f"/coach/mobility-library/{item['id']}").json() == {"ok": True}
    names = [x["name"] for x in coach_client.get("/coach/mobility-library?kind=aquecimento").json()]
    assert "Sots Press" not in names
    assert coach_client.patch(f"/coach/mobility-library/{item['id']}", json={"name": "x"}).status_code == 404
    # cadastrar de novo com o mesmo nome funciona (reaproveita o item apagado)
    again = _novo(coach_client, "Sots Press", "Snatch", video_url="https://youtu.be/s")
    assert again["id"] == item["id"] and again["video_url"] == "https://youtu.be/s"


def test_itens_da_carga_inicial_tambem(coach_client, session):
    seed = MobilityLibraryItem(coach_id=None, name="Ankle CARs", joint="Tornozelo", kind="mobilidade", slug="global:ankle cars")
    session.add(seed)
    session.commit()
    r = coach_client.patch(f"/coach/mobility-library/{seed.id}", json={"name": "Ankle CARs (parede)"})
    assert r.status_code == 200
    session.refresh(seed)
    assert seed.slug == "global:ankle cars"  # o slug não muda: a carga inicial não recria o item
    coach_client.delete(f"/coach/mobility-library/{seed.id}")
    assert all(x["id"] != seed.id for x in coach_client.get("/coach/mobility-library").json())


def test_item_de_outra_coach_nao(coach_client, session):
    other = MobilityLibraryItem(coach_id=9999, name="De outra", joint="Snatch", kind="aquecimento", slug="9999:aquecimento:de outra")
    session.add(other)
    session.commit()
    assert coach_client.delete(f"/coach/mobility-library/{other.id}").status_code == 404


# ---------- Pagamentos: total do mês e planilha ----------
HOJE = date(2026, 12, 8)


@pytest.fixture()
def hoje(monkeypatch):
    monkeypatch.setattr(pay, "today_br", lambda: HOJE)
    return HOJE


@pytest.fixture()
def turma(session, athlete_user, hoje):
    athlete_user.name = "Ana Souza"
    athlete_user.vencimento = date(2026, 12, 5)  # atrasada
    athlete_user.due_day = 5
    session.add(athlete_user)
    session.add(AthletePlan(athlete_id=athlete_user.id, plan_name="Experience · 3x na semana", months_total=6, monthly_price=250.0))
    session.add(Payment(athlete_id=athlete_user.id, coach_id=athlete_user.coach_id, due_date=date(2026, 11, 5), amount=250.0,
                        method="pix", status="confirmado", reviewed_at=datetime(2026, 11, 6, 15, tzinfo=timezone.utc)))
    session.add(Payment(athlete_id=athlete_user.id, coach_id=athlete_user.coach_id, due_date=None, amount=1425.0,
                        method="cartao", status="confirmado", reviewed_at=datetime(2026, 12, 2, 15, tzinfo=timezone.utc)))
    session.commit()
    return athlete_user


def test_total_do_mes_na_tela(coach_client, turma):
    m = coach_client.get("/coach/payments").json()["month"]
    assert (m["year"], m["month"], m["received"], m["received_count"], m["upfront_count"]) == (2026, 12, 1425.0, 1, 1)
    assert (m["to_receive"], m["overdue"]) == (250.0, 250.0)


def test_pago_integral_registra_valor(coach_client, session, athlete_user, hoje):
    coach_client.patch(f"/coach/athletes/{athlete_user.id}", json={"payment_mode": "integral", "vencimento": "2027-04-10"})
    assert coach_client.post(f"/coach/athletes/{athlete_user.id}/payments", json={"method": "cartao"}).status_code == 422
    r = coach_client.post(f"/coach/athletes/{athlete_user.id}/payments", json={"method": "cartao", "amount": 1425})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["history"][0]["amount"] == 1425 and body["history"][0]["due_date"] is None
    assert body["status"]["due_date"] == "2027-04-10"  # "pago até" não muda


def _read(client, url):
    path = url.split("://", 1)[1].split("/", 1)[1]
    r = client.get("/" + path)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    return list(csv.reader(io.StringIO(r.content.decode("utf-8"))))


def test_links_do_google_planilhas(coach_client, client, turma):
    assert coach_client.get("/coach/payment-settings/sheet-links").json() == {"enabled": False, "pagamentos": None, "historico": None, "resumo": None}
    links = coach_client.post("/coach/payment-settings/sheet-links").json()
    assert links["enabled"] and "chave=" in links["pagamentos"]

    rows = _read(client, links["pagamentos"])
    assert rows[0][:4] == ["Aluno", "WhatsApp", "Plano", "Valor"]
    assert rows[1][0] == "Ana Souza" and rows[1][3] == "250,00" and rows[1][7] == "Atrasado 3 dias · treino pausado"
    assert rows[1][8].startswith("02/12/2026 · R$ 1.425,00 · Cartão")

    hist = _read(client, links["historico"])
    assert [r[2] for r in hist[1:]] == ["Plano inteiro", "05/11/2026"]

    res = _read(client, links["resumo"])
    assert res[1] == ["Dezembro/2026", "1.425,00", "1", "250,00", "250,00", "1"]
    assert res[2][:3] == ["Novembro/2026", "250,00", "1"] and res[2][3] == ""

    # trocar o link: o antigo para na hora
    new = coach_client.post("/coach/payment-settings/sheet-links").json()
    assert new["pagamentos"] != links["pagamentos"]
    old_path = "/" + links["resumo"].split("://", 1)[1].split("/", 1)[1]
    assert client.get(old_path).status_code == 404
    assert client.get("/planilha/resumo.csv?chave=curta").status_code == 404
    assert client.get("/planilha/outra.csv?chave=" + "x" * 30).status_code == 404


def test_aquecimento_fica_marcado_na_planilha():
    from services.training_plan import normalize_technical

    out = normalize_technical([
        {"name": "Sots Press", "prescription": "2 rounds · 8", "block": "aquecimento"},
        {"name": "Pausas (clean)", "prescription": "2 rounds · 3", "block": "outra coisa"},
        {"name": "Mobilidade: tornozelo"},
    ])
    assert [x.get("block") for x in out] == ["aquecimento", None, None]
