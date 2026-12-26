"""Ambiente fictício: os testes nunca leem o .env nem chamam provedor."""
import os

os.environ.update(
    CHATWOOT_BASE_URL="http://chatwoot.invalid", CHATWOOT_BOT_TOKEN="bot-ficticio",
    CHATWOOT_ADMIN_TOKEN="agente-ficticio", CHATWOOT_BOT_SECRET="",
    WEBHOOK_TOKEN="webhook-ficticio", LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY="",
    TEAM_MAP='{"vendas": 1, "suporte": 2}',
)
