"""Webhook do Agent Bot do Chatwoot.

Fluxo:
  cliente manda msg no WhatsApp
    -> Chatwoot cria conversa em 'pending' e dispara 'message_created'
    -> este serviço roda a triagem com Claude
    -> 'continue': responde e segue em 'pending' (bot continua)
    -> 'handoff' : posta resumo (nota interna), aplica labels, prioridade,
                   atribui ao TIME e muda status p/ 'open'
    -> conversa cai na fila do time; um atendente se auto-atribui (pull)
"""
import asyncio
import contextlib
import hashlib
import hmac
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Request, Response

from .config import settings
from .chatwoot import MARCA_RESPOSTA, Chatwoot
from .triage import LABELS_PERMITIDAS, fallback_decision, triage

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("triage-bot")

cw = Chatwoot()

# Um lock por conversa: mensagens rápidas do mesmo cliente são processadas
# uma de cada vez (evita triagens e respostas duplicadas). Vale porque o
# serviço roda num único processo; com múltiplos workers seria preciso um
# lock externo (ex.: Redis).
_conv_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

# Última mensagem respondida por conversa, neste processo. Cobre o intervalo
# em que a resposta ainda não aparece no histórico do Chatwoot.
_respondidas: dict[int, int] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_auto_return_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await cw.aclose()


app = FastAPI(title="Chatwoot Triage Bot", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


def _verify_signature(body: bytes, signature: str | None) -> bool:
    """Verifica a assinatura HMAC-SHA256 do webhook, se o secret estiver setado."""
    if not settings.chatwoot_bot_secret:
        return True  # verificação desligada
    if not signature:
        return False
    expected = hmac.new(
        settings.chatwoot_bot_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    sig = signature.split("=", 1)[-1]  # aceita formato "sha256=<hex>" ou "<hex>"
    return hmac.compare_digest(expected, sig)


@app.post("/webhook")
@app.post("/webhook/{token}")
async def webhook(
    request: Request, background: BackgroundTasks, token: str | None = None
) -> Response:
    # O Chatwoot não assina webhooks de Agent Bot; a autenticação real é o
    # token secreto embutido na outgoing_url (/webhook/<token>).
    # Comparação em tempo constante: `!=` vaza, pelo tempo de resposta,
    # quantos caracteres do palpite já estão certos.
    if not hmac.compare_digest((token or "").encode(), settings.webhook_token.encode()):
        return Response(status_code=401)

    raw = await request.body()
    if not _verify_signature(raw, request.headers.get("X-Chatwoot-Signature")):
        return Response(status_code=401)

    payload = await request.json()

    # Só nos importam mensagens novas DO CLIENTE
    if payload.get("event") != "message_created":
        return Response(status_code=200)
    if payload.get("message_type") != "incoming":
        return Response(status_code=200)

    conv = payload.get("conversation", {}) or {}
    # Só agimos enquanto a conversa está com o bot (pending). Se um humano já
    # assumiu (open) ou foi resolvida, ficamos quietos.
    status = conv.get("status") or (conv.get("meta") or {}).get("status")
    if status and status != "pending":
        return Response(status_code=200)

    display_id = conv.get("display_id") or conv.get("id")
    if display_id is None:
        log.warning("payload sem display_id; ignorando")
        return Response(status_code=200)

    # 200 imediato: o Chatwoot dá timeout rápido em webhooks; o trabalho
    # pesado (Claude + chamadas de API) roda em background.
    background.add_task(_process, display_id, payload.get("id"))
    return Response(status_code=200)


def _ja_respondida(display_id: int, message_id: int, mensagens: list[dict]) -> bool:
    """O Chatwoot reenvia o webhook quando não recebe o 200 a tempo.

    Não basta haver resposta DEPOIS da mensagem: se o cliente escreve A e B em
    seguida, a resposta de A chega depois de B, e B ficaria sem resposta. Por
    isso cada resposta leva o id da mensagem que ela atende."""
    return _respondidas.get(display_id) == message_id or any(
        (m.get("content_attributes") or {}).get(MARCA_RESPOSTA) == message_id
        for m in mensagens
    )


async def _process(display_id: int, message_id: int | None) -> None:
    async with _conv_locks[display_id]:
        try:
            # Busca a conversa completa p/ ter o histórico confiável
            full = await cw.get_conversation(display_id)
            if full.get("status") not in (None, "pending"):
                return
            # O GET da conversa só traz a última mensagem; sem o histórico o
            # bot responde cada mensagem como se fosse a primeira.
            if cw.admin_client is not None:
                full["messages"] = await cw.get_messages(display_id)

            incoming = [
                m for m in full.get("messages", [])
                if m.get("message_type") == 0 and not m.get("private")
            ]

            # Debounce: se o cliente já mandou mensagem mais nova que a que
            # disparou este webhook, deixa só a última responder — quem manda
            # 3 mensagens seguidas recebe 1 resposta, não 3.
            if message_id is not None and incoming and incoming[-1].get("id") != message_id:
                return

            if message_id is None and incoming:
                message_id = incoming[-1].get("id")
            if message_id is not None and _ja_respondida(
                display_id, message_id, full.get("messages", [])
            ):
                log.info("conv %s: mensagem %s já respondida; ignorando repetição",
                         display_id, message_id)
                return

            # Áudio/foto/anexo sem texto: o bot não entende mídia — avisa e
            # entrega direto a um humano em vez de responder no escuro.
            last = incoming[-1] if incoming else {}
            if last.get("attachments") and not (last.get("content") or "").strip():
                decision = fallback_decision(
                    reply=(
                        "Recebi seu arquivo/áudio! Vou te passar para um de "
                        "nossos atendentes, um momento."
                    ),
                    summary=(
                        "Cliente enviou mídia (áudio/imagem/arquivo) — "
                        "triagem automática não se aplica."
                    ),
                    labels=["midia"],
                )
            else:
                decision = await triage(full)

            log.info("conv %s -> action=%s dept=%s", display_id,
                     decision.get("action"), decision.get("department"))

            reply = (decision.get("reply") or "").strip()
            if reply:
                await cw.send_message(display_id, reply, private=False,
                                      respondendo_a=message_id)
                if message_id is not None:
                    _respondidas[display_id] = message_id

            if decision.get("action") == "handoff":
                await _handoff(display_id, decision)

        except Exception:
            log.exception("erro processando conversa %s", display_id)


async def _handoff(display_id: int, decision: dict) -> None:
    # Cada etapa é best-effort: uma falha isolada (ex.: team_id errado no
    # TEAM_MAP) não pode impedir o status de virar 'open' — senão a conversa
    # fica presa com o bot DEPOIS de ele já ter prometido a transferência.
    # Labels vêm do LLM, e o texto do cliente influencia o LLM: só entram as
    # da lista fechada, para ninguém criar ou aplicar label arbitrária.
    labels = [l for l in (decision.get("labels") or [])
              if isinstance(l, str) and l in LABELS_PERMITIDAS]
    if labels:
        try:
            await cw.add_labels(display_id, labels)
        except Exception:
            log.exception("falha ao aplicar labels")

    priority = decision.get("priority")
    if priority in ("urgent", "high", "medium", "low"):
        try:
            await cw.set_priority(display_id, priority)
        except Exception:
            log.exception("falha ao setar prioridade")

    # Resumo como nota interna (private) — primeira coisa que o atendente lê
    summary = decision.get("summary")
    if summary:
        try:
            await cw.send_message(display_id, f"🤖 Triagem: {summary}", private=True)
        except Exception:
            log.exception("falha ao postar nota interna")

    # Atribui ao time (sem agente) -> fila do time
    team_id = settings.teams.get(decision.get("department"))
    if team_id:
        try:
            await cw.assign_team(display_id, team_id)
        except Exception:
            log.exception("falha ao atribuir time (team_id=%s)", team_id)

    # Abre p/ humanos. Bot para de responder automaticamente nesta conversa.
    await cw.set_status(display_id, "open")


async def _auto_return_loop() -> None:
    """Roda em background pela vida inteira do processo: a cada N minutos,
    devolve ao bot conversas 'open' (com humano) paradas há muito tempo."""
    interval = max(settings.auto_return_check_minutes, 1) * 60
    while True:
        try:
            await _auto_return_inactive_conversations()
        except Exception:
            log.exception("erro no loop de devolução automática por inatividade")
        await asyncio.sleep(interval)


async def _auto_return_inactive_conversations() -> None:
    if not settings.chatwoot_admin_token:
        return  # sem CHATWOOT_ADMIN_TOKEN, a checagem fica desligada

    threshold = time.time() - settings.auto_return_hours * 3600
    try:
        conversations = await cw.list_conversations(
            status="open", inbox_id=settings.auto_return_inbox_id
        )
    except Exception:
        log.exception("falha ao listar conversas 'open' p/ devolução automática")
        return

    for conv in conversations:
        last_activity = conv.get("last_activity_at")
        if not last_activity or last_activity >= threshold:
            continue  # ainda dentro do prazo

        display_id = conv.get("display_id") or conv.get("id")
        if display_id is None:
            continue

        idle_hours = (time.time() - last_activity) / 3600
        try:
            # Nota interna (só agentes veem) — o cliente NÃO recebe nada,
            # a devolução é silenciosa do lado dele.
            await cw.send_message(
                display_id,
                f"🤖 Conversa devolvida à triagem automática após "
                f"{idle_hours:.0f}h sem atividade.",
                private=True,
            )
            await cw.set_status(display_id, "pending")
            log.info("conv %s devolvida ao bot por inatividade (%.1fh)",
                     display_id, idle_hours)
        except Exception:
            log.exception("falha ao devolver conversa %s por inatividade", display_id)
