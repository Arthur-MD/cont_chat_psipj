"""7.2: sem o segredo o bot não sobe, e só quem o conhece aciona a triagem."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import main
from app.config import Settings

BOT = Path(__file__).resolve().parent.parent
MENSAGEM = {"event": "message_created", "message_type": "incoming", "id": 10,
            "conversation": {"display_id": 7, "status": "pending"}}


class SegredoObrigatorioTests(unittest.TestCase):
    def test_sem_segredo_a_configuracao_e_recusada_sem_mostrar_outros_segredos(self):
        for extra in ({}, {"webhook_token": ""}, {"webhook_token": "   "}):
            with self.subTest(extra=extra), patch.dict("os.environ", clear=True):
                with self.assertRaises(ValueError) as erro:
                    Settings(_env_file=None, chatwoot_bot_token="segredo-do-bot", **extra)
                self.assertIn("webhook_token", str(erro.exception))
                self.assertNotIn("segredo-do-bot", str(erro.exception))

    def test_servico_nao_sobe_sem_segredo(self):
        codigo = ("import os; os.environ.update(CHATWOOT_BOT_TOKEN='x', WEBHOOK_TOKEN='')\n"
                  "import app.main")
        saida = subprocess.run([sys.executable, "-c", codigo], cwd=BOT, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(saida.returncode, 0)
        self.assertIn("WEBHOOK_TOKEN vazio", saida.stderr)

    def test_url_com_segredo_nao_vai_para_o_log_de_acesso(self):
        comando = [l for l in (BOT / "Dockerfile").read_text(encoding="utf-8").splitlines() if l.startswith("CMD")]
        self.assertIn("--no-access-log", comando[-1])


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.http = TestClient(main.app)
        patcher = patch.object(main, "_process", new=AsyncMock())
        self.processar = patcher.start()
        self.addCleanup(patcher.stop)

    def test_origem_sem_credencial_nao_agenda_trabalho(self):
        for caminho in ("/webhook", "/webhook/errado", "/webhook/webhook-ficticio0"):
            with self.subTest(caminho=caminho):
                self.assertEqual(self.http.post(caminho, json=MENSAGEM).status_code, 401)
        self.processar.assert_not_called()

    def test_origem_valida_chega_a_triagem(self):
        self.assertEqual(self.http.post("/webhook/webhook-ficticio", json=MENSAGEM).status_code, 200)
        self.processar.assert_awaited_once_with(7, 10)
