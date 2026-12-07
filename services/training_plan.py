"""Helpers para o JSON de planilhas (`plan` da TrainingSheet).

  - normalize_plan_for_sheet: resolve nomes pra exercise_id, normaliza séries.
  - resolve_exercise_id_by_name: lookup por nome normalizado.
  - week_anchor / week_start / current_week: a semana da planilha vira sempre na segunda.
  - compute_end_date: data final = domingo da última semana.
  - build_default_plan: scaffold inicial de plano (todos os dias, sem exercícios).
  - normalize_technical: limpa o bloco "Técnicos" de um dia.
"""
import json
import re
from datetime import date, timedelta
from typing import Optional

from sqlmodel import Session, select

from models import Exercise


def week_anchor(start_date: date) -> date:
    """Segunda-feira em que conta a semana 1.

    A semana vira sempre na segunda. Começou de segunda a sexta: vale a segunda
    daquela semana. Começou no sábado ou domingo: a semana 1 é a que vem.
    """
    wd = start_date.weekday()
    if wd >= 5:
        return start_date + timedelta(days=7 - wd)
    return start_date - timedelta(days=wd)


def week_start(start_date: date, week_number: int) -> date:
    """Segunda-feira da semana N da planilha."""
    return week_anchor(start_date) + timedelta(days=(week_number - 1) * 7)


def current_week(start_date: Optional[date], weeks: int, today: date, unlocked_week: Optional[int] = None) -> int:
    """Semana atual (1..weeks); 0 antes de começar. A coach pode liberar antes da hora."""
    if not start_date or not weeks:
        return 0
    if today < start_date and not unlocked_week:
        return 0
    by_date = max(1, (today - week_anchor(start_date)).days // 7 + 1) if today >= start_date else 0
    return min(max(by_date, unlocked_week or 0), weeks)


def compute_end_date(start_date: date, weeks: int) -> date:
    weeks = int(weeks or 4)
    if weeks <= 1:
        weeks = 1
    return week_anchor(start_date) + timedelta(days=weeks * 7 - 1)


def build_default_plan(weeks: int, same_weeks: bool) -> dict:
    days_order = [
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]

    def make_week(week_number: int):
        return {
            "week_number": week_number,
            "days": [
                {"day": day, "rest": False, "coach_notes": "", "exercises": [], "technical": []}
                for day in days_order
            ],
        }

    base_week = make_week(1)

    if same_weeks:
        weeks_list = []
        for i in range(weeks):
            week_copy = json.loads(json.dumps(base_week))
            week_copy["week_number"] = i + 1
            weeks_list.append(week_copy)
    else:
        weeks_list = [make_week(i + 1) for i in range(weeks)]

    return {"weeks": weeks_list}


def _norm_name(s: str) -> str:
    s = (s or "").strip().lower()
    s = s.replace("&", "and")
    s = s.replace("—", "-").replace("–", "-")
    s = re.sub(r"\s+", " ", s)
    return s


def _strip_notes(s: str) -> str:
    """Remove observações entre parênteses: 'Push Press (sem deslocamento)' -> 'push press'."""
    s = re.sub(r"\([^)]*\)", " ", s or "")
    return _norm_name(s)


# Variações de nome usadas nas planilhas -> nome na biblioteca.
_NAME_ALIASES = {
    "ohs - overhead squat": "overhead squat (ohs)",
    "ohs": "overhead squat (ohs)",
    "overhead squat": "overhead squat (ohs)",
    "split jerk das costas": "split jerk (back rack)",
    "shoulder press (strict press)": "strict press",
    "shoulder press": "strict press",
    "push jerk das costas": "push jerk (back rack)",
}


def resolve_exercise_id_by_name(
    session: Session,
    *,
    coach_id: int,
    name: str,
    ex_type: str,  # "lpo" | "accessory"
) -> Optional[int]:
    nn = _norm_name(name)
    if not nn:
        return None

    # globais + do coach
    candidates = session.exec(
        select(Exercise).where(
            Exercise.is_active == True,
            Exercise.type == ex_type,
            (Exercise.coach_id == None) | (Exercise.coach_id == coach_id),
        )
    ).all()

    def unique(pred) -> Optional[int]:
        hits = [e for e in candidates if pred(e)]
        return hits[0].id if len(hits) == 1 else None

    # 1) nome exato
    found = unique(lambda e: _norm_name(e.name) == nn)
    if found:
        return found

    # 2) apelidos conhecidos
    stripped = _strip_notes(name)
    alias = _NAME_ALIASES.get(nn) or _NAME_ALIASES.get(stripped)
    if alias:
        found = unique(lambda e: _norm_name(e.name) == alias)
        if found:
            return found

    # 3) ignorando observações entre parênteses no nome digitado
    if stripped and stripped != nn:
        found = unique(lambda e: _norm_name(e.name) == stripped)
        if found:
            return found

    return None


def normalize_plan_for_sheet(
    session: Session,
    *,
    coach_id: int,
    raw_plan: dict,
) -> dict:
    """Normaliza o plano antes de salvar/retornar.

    - Migra do formato antigo ("exercises") pro novo ("lpo_exercises").
    - Resolve exercise_id por nome quando faltar.
    - Garante shape consistente de séries e flags de acessório.
    """
    plan = raw_plan or {}
    weeks = plan.get("weeks") or []

    for w in weeks:
        days = w.get("days") or []
        for d in days:
            d["coach_notes"] = d.get("coach_notes") or ""

            if "lpo_exercises" not in d:
                d["lpo_exercises"] = d.get("exercises") or []
            if "accessories" not in d:
                d["accessories"] = []

            # ---- LPO ----
            normalized_lpo = []
            for ex in (d.get("lpo_exercises") or []):
                name = (ex.get("name") or "").strip()
                if not name:
                    continue

                ex["series"] = ex.get("series") or []

                is_complex = bool(ex.get("is_complex"))
                if not is_complex:
                    if ex.get("exercise_id") in (None, "", 0):
                        found = resolve_exercise_id_by_name(
                            session,
                            coach_id=coach_id,
                            name=name,
                            ex_type="lpo",
                        )
                        if found:
                            ex["exercise_id"] = found

                normalized_lpo.append(ex)

            d["lpo_exercises"] = normalized_lpo
            # compat com telas antigas
            d["exercises"] = d["lpo_exercises"]

            # ---- Accessories ----
            normalized_acc = []
            for ax in (d.get("accessories") or []):
                name = (ax.get("name") or "").strip()
                if not name:
                    continue

                ax["series"] = ax.get("series") or []
                ax["allow_weight_input"] = bool(ax.get("allow_weight_input", True))

                # acessórios não têm percent
                for s in ax["series"]:
                    s.pop("percent", None)

                if ax.get("exercise_id") in (None, "", 0):
                    found = resolve_exercise_id_by_name(
                        session,
                        coach_id=coach_id,
                        name=name,
                        ex_type="accessory",
                    )
                    if found:
                        ax["exercise_id"] = found

                normalized_acc.append(ax)

            d["accessories"] = normalized_acc

            # ---- Técnicos (aquecimento neural, barra vazia) ----
            d["technical"] = normalize_technical(d.get("technical"))

    return {"weeks": weeks}


def _clean_text(v, limit: int) -> str:
    return str(v or "").strip()[:limit]


def normalize_technical(raw) -> list:
    """Bloco "Técnicos" do dia: itens sem carga, sem % e sem séries.

    Cada item: {name, prescription, instructions, video_url}.
    Itens sem nome são descartados; link de vídeo só se começar com http(s).
    """
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = _clean_text(item.get("name"), 200)
        if not name:
            continue
        video = _clean_text(item.get("video_url"), 500)
        if not re.match(r"^https?://", video, re.IGNORECASE):
            video = ""
        out.append({
            "name": name,
            "prescription": _clean_text(item.get("prescription"), 120) or None,
            "instructions": _clean_text(item.get("instructions"), 2000) or None,
            "video_url": video or None,
        })
    return out
