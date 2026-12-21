"""Engine SQLAlchemy + provider de sessão.

Importado por security, routers e main.
"""
from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel, create_engine

from config import DATABASE_URL

# Render/Heroku às vezes entregam a URL com prefixo "postgres://",
# que o SQLAlchemy 2.0 não aceita. Normaliza para "postgresql://".
_db_url = DATABASE_URL
if _db_url.startswith("postgres://"):
    _db_url = _db_url.replace("postgres://", "postgresql://", 1)

engine = create_engine(_db_url, echo=False)


def get_session():
    """Dependency do FastAPI: yields uma Session por request."""
    with Session(engine) as session:
        yield session


def _ensure_columns() -> None:
    """Adiciona colunas novas a tabelas já existentes.

    `create_all` cria tabelas que faltam, mas NUNCA faz ALTER em tabelas
    existentes. Como o deploy do Render não roda Alembic, garantimos aqui,
    de forma idempotente, as colunas adicionadas depois da criação da tabela.
    """
    try:
        insp = inspect(engine)
        if insp.has_table("exercise"):
            cols = {c["name"] for c in insp.get_columns("exercise")}
            if "rm_source_exercise_id" not in cols:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "ALTER TABLE exercise "
                            "ADD COLUMN rm_source_exercise_id INTEGER"
                        )
                    )

        # "user" é palavra reservada no Postgres → precisa de aspas.
        if insp.has_table("user"):
            user_cols = {c["name"] for c in insp.get_columns("user")}
            if "must_change_password" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            'ALTER TABLE "user" '
                            "ADD COLUMN must_change_password BOOLEAN "
                            "NOT NULL DEFAULT FALSE"
                        )
                    )
            if "coach_id" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text('ALTER TABLE "user" ADD COLUMN coach_id INTEGER')
                    )
            if "whatsapp" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text('ALTER TABLE "user" ADD COLUMN whatsapp VARCHAR')
                    )
            # Pagamento: dia do vencimento, mensal/integral e link de cartão.
            if "due_day" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(text('ALTER TABLE "user" ADD COLUMN due_day INTEGER'))
            if "payment_mode" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE \"user\" ADD COLUMN payment_mode VARCHAR NOT NULL DEFAULT 'mensal'"
                    ))
            if "payment_link" not in user_cols:
                with engine.begin() as conn:
                    conn.execute(text('ALTER TABLE "user" ADD COLUMN payment_link VARCHAR'))

        # Links do Google Planilhas (pagamentos).
        if insp.has_table("coachpaymentsettings"):
            cps_cols = {c["name"] for c in insp.get_columns("coachpaymentsettings")}
            if "sheet_token" not in cps_cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE coachpaymentsettings ADD COLUMN sheet_token VARCHAR"))

        # Semana liberada antes da hora pela coach.
        if insp.has_table("trainingsheet"):
            ts_cols = {c["name"] for c in insp.get_columns("trainingsheet")}
            if "unlocked_week" not in ts_cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE trainingsheet ADD COLUMN unlocked_week INTEGER"))

        # Status + observação por série (recurso de check-in por série).
        if insp.has_table("trainingsetexecution"):
            tse_cols = {
                c["name"] for c in insp.get_columns("trainingsetexecution")
            }
            if "status" not in tse_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "ALTER TABLE trainingsetexecution "
                            "ADD COLUMN status VARCHAR"
                        )
                    )
            if "marked_by_coach" not in tse_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "ALTER TABLE trainingsetexecution "
                            "ADD COLUMN marked_by_coach BOOLEAN NOT NULL DEFAULT FALSE"
                        )
                    )
            if "note" not in tse_cols:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "ALTER TABLE trainingsetexecution "
                            "ADD COLUMN note VARCHAR"
                        )
                    )
        # Biblioteca: mobilidade e aquecimento técnico na mesma tabela.
        if insp.has_table("mobilitylibraryitem"):
            lib_cols = {c["name"] for c in insp.get_columns("mobilitylibraryitem")}
            if "kind" not in lib_cols:
                with engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE mobilitylibraryitem ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'mobilidade'"
                    ))

        # Competições do atleta (aba Plano).
        if insp.has_table("traininggoal"):
            goal_cols = {c["name"] for c in insp.get_columns("traininggoal")}
            if "competitions" not in goal_cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE traininggoal ADD COLUMN competitions JSON"))

        # Trecho do vídeo escolhido pelo atleta + "tudo certo" da coach.
        if insp.has_table("videosubmission"):
            vs_cols = {c["name"] for c in insp.get_columns("videosubmission")}
            for col, ddl in (
                ("trim_start", "FLOAT"),
                ("trim_end", "FLOAT"),
                ("all_good", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("coach_message", "VARCHAR"),
                ("load_label", "VARCHAR"),
            ):
                if col not in vs_cols:
                    with engine.begin() as conn:
                        conn.execute(text(f"ALTER TABLE videosubmission ADD COLUMN {col} {ddl}"))

        # Desenho da coach sobre o vídeo (correção no quadro pausado).
        if insp.has_table("videocorrection"):
            vc_cols = {c["name"] for c in insp.get_columns("videocorrection")}
            if "drawing" not in vc_cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE videocorrection ADD COLUMN drawing JSON"))
            if "zoom" not in vc_cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE videocorrection ADD COLUMN zoom JSON"))
    except Exception as exc:  # noqa: BLE001 — não derruba o startup por isso
        print(f"[db] _ensure_columns falhou (ignorado): {exc}")


def create_db_and_tables() -> None:
    """Cria todas as tabelas registradas em SQLModel.metadata."""
    SQLModel.metadata.create_all(engine)
    _ensure_columns()
