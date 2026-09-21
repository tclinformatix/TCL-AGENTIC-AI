# Nexora AI

The agentic service of the Nexora suite. It owns conversations and the agent
runtime; it owns no users, no employees and no company records.

```
Browser ──Bearer <HRM JWT>──▶ Nexora AI ──signed + same JWT──▶ HRM / ERP
                                  │
                                  └──▶ model backend (Ollama by default)
```

## Running it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then fill it in
python manage.py migrate
python manage.py check_mesh   # proves HRM and ERP accept our signature

# Served by uvicorn, not gunicorn -- see _README_DOCS/NEXORA_AI.md for why.
uvicorn nexora_ai.asgi:application --host 0.0.0.0 --port 8100 --reload

# Or, for the Django dev server. Both bind every interface, so the service
# answers on localhost and on the machine's LAN address; the frontend follows
# whichever host the app was opened from. `runserver 127.0.0.1:8100` still
# restricts it to loopback if that is what you want.
python manage.py runserver          # -> 0.0.0.0:8100

celery -A nexora_ai worker -l info
celery -A nexora_ai beat -l info
```

## Tests

```bash
PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test \
  python manage.py test tests
```

The suite never touches the network: `nexora_ai/test_runner.py` replaces the
HTTP session with one that refuses, so a test that forgot to patch its client
fails loudly instead of quietly calling the real HRM dev server.

## Where things are

| Path | What it is |
|---|---|
| `authentication/` | Identity. Validates HRM tokens, verifies inbound mesh signatures. |
| `authentication/signing.py` | The mesh signature. One implementation, both directions. |
| `service_gateway/` | Outbound calls to HRM and ERP, with circuit breakers. |
| `conversations/` | Chat storage and the REST + SSE API. |
| `agent/providers/` | The LLM abstraction. Switching backend is an `.env` change. |
| `agent/runtime.py` | Owns the message rows and the lifecycle of one generation. |
| `agent/loop.py` | The agent loop: resolve access, route tools, run, gate the text. |
| `agent/capabilities.py` | What this person may ask for. Resolved in Python, costs no tokens. |
| `agent/grounding.py` | **The assistant cannot claim what it did not do.** Read this one. |
| `agent/budget.py` | What the configured model is trusted with. One table, scales up. |
| `agent/tools/` | The abilities: declaration, routing, execution, results. |
| `authentication/access_client.py` | One call to HRM for the caller's permissions and locations. |
| `tests/` | Auth, access, gateway, conversations, providers, compaction, grounding. |

Architecture, the auth contract, the storage design and the deploy runbook:
[`_README_DOCS/NEXORA_AI.md`](_README_DOCS/NEXORA_AI.md).
