"""Avisos no celular do atleta via Web Push (padrão dos navegadores).

Precisa de duas variáveis de ambiente (geradas uma vez, ver o recado pro admin):
  VAPID_PUBLIC_KEY   chave pública (vai pro app)
  VAPID_PRIVATE_KEY  chave privada (fica só no servidor)
  VAPID_SUBJECT      (opcional) contato do admin, ex.: "mailto:...". Padrão: o site do app

Sem elas, nada é enviado (só registra no log) e nada quebra.
"""
import json
import logging
import os
from typing import Optional

from sqlmodel import Session, select

from models import NotificationLog, PushSubscription

logger = logging.getLogger(__name__)


def vapid_public_key() -> Optional[str]:
    return os.getenv("VAPID_PUBLIC_KEY") or None


def is_push_configured() -> bool:
    return bool(os.getenv("VAPID_PUBLIC_KEY") and os.getenv("VAPID_PRIVATE_KEY"))


def send_push(sub: PushSubscription, payload: dict) -> int:
    """Manda um aviso pra uma inscrição. Devolve o status HTTP (0 = falhou antes)."""
    from pywebpush import WebPushException, webpush

    try:
        resp = webpush(
            subscription_info={"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=os.getenv("VAPID_PRIVATE_KEY"),
            vapid_claims={"sub": os.getenv("VAPID_SUBJECT") or "https://coach-pam.vercel.app"},
            ttl=60 * 60 * 24,
            timeout=5,
        )
        return getattr(resp, "status_code", 201) or 201
    except WebPushException as exc:  # noqa: PERF203
        status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
        logger.warning("[push] falhou (%s): %s", status, exc)
        return status
    except Exception as exc:  # noqa: BLE001 — aviso nunca derruba quem chamou
        logger.warning("[push] erro: %r", exc)
        return 0


def already_sent(session: Session, user_id: int, kind: str, ref: str) -> bool:
    return (
        session.exec(
            select(NotificationLog.id).where(
                NotificationLog.user_id == user_id, NotificationLog.kind == kind, NotificationLog.ref == ref
            )
        ).first()
        is not None
    )


def notify_user(
    session: Session,
    user_id: int,
    body: str,
    url: str = "/",
    kind: str = "geral",
    ref: Optional[str] = None,
    title: str = "Coach Pâm",
) -> int:
    """Manda o aviso pra todos os aparelhos do usuário. Devolve quantos receberam.

    Com `ref`, o mesmo aviso (kind + ref) só sai uma vez.
    Inscrições que o navegador cancelou (404/410) são apagadas.
    """
    if ref and already_sent(session, user_id, kind, ref):
        return 0
    subs = session.exec(select(PushSubscription).where(PushSubscription.user_id == user_id)).all()
    if not subs:
        return 0
    if not is_push_configured():
        logger.info("[push] VAPID ausente; aviso não enviado: %s", body)
        return 0
    payload = {"title": title, "body": body, "url": url, "tag": f"{kind}:{ref or ''}"}
    delivered = 0
    for sub in subs:
        status = send_push(sub, payload)
        if 200 <= status < 300:
            delivered += 1
        elif status in (404, 410):
            session.delete(sub)
    if ref and delivered:
        session.add(NotificationLog(user_id=user_id, kind=kind, ref=ref))
    session.commit()
    return delivered
