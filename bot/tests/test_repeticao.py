"""7.3: a mesma mensagem recebe uma resposta só, e nenhuma fica sem resposta."""
import asyncio
import unittest
from unittest.mock import patch

import httpx

from app import main
from app.chatwoot import Chatwoot


class ChatwootFalso:
    """Guarda a conversa em memória, no formato da API do Chatwoot 4.15."""
    admin_client = object()

    def __init__(self):
        self.mensagens, self.status, self.falha_no_envio = [], "pending", None

    def cliente_escreve(self, texto):
        self.mensagens.append({"id": len(self.mensagens) + 1, "message_type": 0, "content": texto, "private": False})
        return self.mensagens[-1]["id"]

    def respostas(self):
        return [m["content"] for m in self.mensagens if m["message_type"] == 1 and not m["private"]]

    async def get_conversation(self, _):
        return {"status": self.status, "messages": self.mensagens[-1:]}

    async def get_messages(self, _):
        return list(self.mensagens)

    async def send_message(self, _, content, private=False, respondendo_a=None):
        gravou, self.falha_no_envio = self.falha_no_envio, None
        if gravou is not False:
            self.mensagens.append({
                "id": len(self.mensagens) + 1, "message_type": 1, "content": content, "private": private,
                "content_attributes": {"triagem_respondendo_a": respondendo_a} if respondendo_a else {},
            })
        if gravou is not None:
            raise httpx.ReadTimeout("sem confirmação")

    async def set_status(self, _, status):
        self.status = status

    async def _nada(self, *_):
        return None

    add_labels = set_priority = assign_team = _nada


class RepeticaoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cw, self.acao, self.durante = ChatwootFalso(), "continue", None
        main._respondidas.clear()
        main._conv_locks.clear()

        async def triage(conversa):
            ultima = [m for m in conversa["messages"] if m["message_type"] == 0][-1]["content"]
            if self.durante:
                acontece, self.durante = self.durante, None
                acontece()
            await asyncio.sleep(0)
            return {"reply": f"resposta a {ultima}", "action": self.acao, "department": "vendas"}

        for alvo, novo in (("cw", self.cw), ("triage", triage)):
            p = patch.object(main, alvo, novo)
            p.start()
            self.addCleanup(p.stop)

    async def test_reentrega_nao_responde_de_novo(self):
        a = self.cw.cliente_escreve("A")
        await asyncio.gather(main._process(7, a), main._process(7, a))
        await main._process(7, a)
        self.assertEqual(self.cw.respostas(), ["resposta a A"])

    async def test_reentrega_depois_de_reiniciar_nao_responde_de_novo(self):
        a = self.cw.cliente_escreve("A")
        await main._process(7, a)
        main._respondidas.clear()
        await main._process(7, a)
        self.cw.admin_client = None  # sem token de agente: só vê a última mensagem
        await main._process(7, a)
        self.assertEqual(self.cw.respostas(), ["resposta a A"])

    async def test_resposta_que_ainda_nao_aparece_no_historico(self):
        a = self.cw.cliente_escreve("A")
        await main._process(7, a)
        del self.cw.mensagens[1:]
        await main._process(7, a)
        self.assertEqual(self.cw.respostas(), [])

    async def test_mensagem_que_chega_durante_a_resposta_nao_e_perdida(self):
        for reinicia in (False, True):
            with self.subTest(reinicia=reinicia):
                self.setUp()
                a, b = self.cw.cliente_escreve("A"), 2
                self.durante = lambda: self.cw.cliente_escreve("B")
                await main._process(7, a)
                if reinicia:
                    main._respondidas.clear()
                await main._process(7, b)
                self.assertEqual(self.cw.respostas(), ["resposta a A", "resposta a B"])

    async def test_mensagem_nova_e_respondida(self):
        for texto in ("A", "B"):
            await main._process(7, self.cw.cliente_escreve(texto))
        self.assertEqual(self.cw.respostas(), ["resposta a A", "resposta a B"])

    async def test_envio_sem_confirmacao(self):
        # (gravou no Chatwoot?, respostas ao final): só repete se não chegou lá.
        for gravou in (True, False):
            with self.subTest(gravou=gravou):
                self.setUp()
                a = self.cw.cliente_escreve("A")
                self.cw.falha_no_envio = gravou
                with self.assertLogs("triage-bot", "ERROR"):
                    await main._process(7, a)
                await main._process(7, a)
                self.assertEqual(self.cw.respostas(), ["resposta a A"])

    async def test_depois_do_encaminhamento_o_bot_se_cala(self):
        self.acao = "handoff"
        a = self.cw.cliente_escreve("A")
        await main._process(7, a)
        self.assertEqual(self.cw.status, "open")
        await main._process(7, a)
        self.cw.status = "pending"  # devolvida ao bot por inatividade
        await main._process(7, a)
        self.assertEqual(self.cw.respostas(), ["resposta a A"])


class MarcaNaRespostaTests(unittest.IsolatedAsyncioTestCase):
    async def test_resposta_leva_o_id_da_mensagem_e_a_nota_interna_nao(self):
        corpos = []

        def responder(pedido):
            corpos.append(pedido.read().decode())
            return httpx.Response(200, json={})

        cw = Chatwoot()
        cw.client = httpx.AsyncClient(transport=httpx.MockTransport(responder))
        await cw.send_message(7, "oi", respondendo_a=10)
        await cw.send_message(7, "nota", private=True)
        self.assertIn('"content_attributes":{"triagem_respondendo_a":10}', corpos[0].replace(" ", ""))
        self.assertNotIn("content_attributes", corpos[1])
