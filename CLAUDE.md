# Nexora AI — working notes

Read this before changing anything here. It records the decisions this service
rests on and the mistakes already made and paid for, so they are not made twice.

---

## 1. What this service is

A satellite of the Nexora mesh. It owns conversations and the agent runtime.
It owns **no users, no employees, no companies** — HRM is the only system that
decides who someone is and what they may do. Do not add a user table. If some
identity fact is needed, get it from HRM's token validation or by calling HRM.

Layout:

| App | Responsibility |
|---|---|
| `authentication/` | Identity. Validates HRM tokens; verifies inbound mesh signatures. |
| `authentication/signing.py` | **The** mesh signature. One implementation, both directions. |
| `service_gateway/` | Outbound calls to HRM and ERP. Circuit breakers live here. |
| `conversations/` | Chat storage, REST + SSE API, Celery tasks. |
| `agent/providers/` | LLM abstraction. Backend chosen by name at runtime. |
| `agent/runtime.py` | Produces one reply. The agent loop attaches here. |
| `agent/tools/registry.py` | Where abilities get declared. Nothing registered yet. |
| `system_manager/` | Health endpoints, ops commands. |

---

## 2. Talking to HRM and ERP — the contract

Three headers, and an HMAC over a string built from two of them plus the body:

```
X-Service-Name       nexora_ai
X-Timestamp          1700000000          (unix seconds, as a string)
X-Service-Signature  HMAC-SHA256(secret, "<name>:<timestamp>:<body>")
```

Use `service_gateway.hrm.hrm` / `service_gateway.erp.erp`. Never hand-roll a
request; `ServiceClient` already gets the details right.

### Which secret — this trips people up

There are two schemes in the suite and **only one is really used**:

| Mode | Secret | Verified by |
|---|---|---|
| `shared` (**default**) | `SERVICE_AUTH_SECRET` | HRM's `/api/auth/service/validate-token/`, HRM's `authentication/utils/service_auth.ServiceAuthentication`, ERP's `sync_consumer/authentication.py` — i.e. nearly everything |
| `pair` (opt in per call) | `SERVICE_SECRET_NEXORA_AI_TO_<TARGET>` | Only endpoints built on HRM's `microservice_auth` app |

Signing with the wrong one gives a 401 that explains nothing. Default to
`shared` unless you have checked the far side's verifier.

### Calls made for a person carry that person's token

```python
hrm.get('/api/whatever/', user_token=request.user.token)
```

HRM and ERP then apply *that person's* permissions. This is the property that
stops this service becoming a way around a permission check. A call with no
`user_token` is service-context and can only reach genuinely service-wide
endpoints. **Never** implement a tool that reaches user data without the token.

### Config that must agree across three repos

| | Nexora AI | HRM | ERP |
|---|---|---|---|
| `SERVICE_NAME` | `nexora_ai` | `hrm` | `erp_service` |
| `ALLOWED_SERVICES` | `["hrm","erp_service"]` | must include `nexora_ai` | must include `nexora_ai` |
| `SERVICE_AUTH_SECRET` | byte-identical in all three | | |

`.env` is gitignored in **all three** repos. Editing it locally does nothing on
the server: production `.env` must be edited on the VPS by hand and the process
restarted, or the new service is refused with `"Unauthorized service"`.

Check it with `python manage.py check_mesh`.

---

## 3. Mistakes already made here — do not repeat

**HRM's `user_id` is a UUID. Company and location ids are integers.**
`User` uses `id = models.UUIDField(primary_key=True)`; `Company` and
`CompanyLocation` use Django's default integer pk. Reading HRM's view is
misleading — it just says `user.id`. This shipped as `BigIntegerField` and blew
up on the first real message. `NexoraUser._coerce_id` now turns the JSON string
into a `uuid.UUID`, because `UUID(x) == str(x)` is **False** and an ownership
check comparing the two would refuse the owner their own data.

> Before storing any id from HRM, check the pk type on HRM's model. Do not infer
> it from a serializer.

**`asyncio.run()` inside a sync view opens a second DB connection.** It starts a
bare event loop with no asgiref context, so every `sync_to_async` ORM call
inside runs on an unrelated thread — outside the request's transaction. Use
`async_to_sync`, which routes those calls back to the calling thread.

**DRF 3.17 has no async handler support.** An `APIView` is dispatched
synchronously, so an async generator inside one only appears to work. The SSE
endpoint is therefore a plain async Django `View` (`conversations/views.py`),
authenticated by the same middleware as everything else.

**`FileField` defaults to `max_length=100`.** The attachment path is
`attachments/<uuid>/<uuid>/<uuid>` = 122 chars; at the default Django silently
truncated the name and appended a random suffix. It is `max_length=255` now.

**Tests need `PROJECT_ENVIRONMENT=test`.** `settings_module.py` maps that env
var to a settings module and **defaults to `dev`** — so a bare
`manage.py test tests` runs against the dev database with the *real* mesh
secret from `.env`, and the nine signature tests fail with 401 because they
sign with the pinned `test-shared-mesh-secret`. That is a wrong command, not a
broken service. `true_test` is HRM's and ERP's convention; here tests use
`settings.test`.

**The dev server must bind `0.0.0.0`.** The frontend resolves this service
against whatever host the app was opened from, so a loopback-bound server is
unreachable the moment the app is opened at the machine's LAN address —
`127.0.0.1` then means the *viewer's* machine. `manage.py` rewrites a bare
`runserver` or `runserver 8100` to `0.0.0.0:8100` (`apply_default_bind`,
covered by `tests/runtime/`). An explicit host still wins.

**Tests must prove interop, not self-consistency.**
`tests/service_auth/reference.py` reimplements HRM's and ERP's verifiers by
hand. If a change there is needed to make tests pass, that change must ship in
HRM and ERP **first**.

---

## 3b. Who may use the assistant

Gated on the HRM feature **`nexora-ai`**, action `view`. HRM owns the grant;
this service only asks.

* **Declared** by `service_gateway/permission_registry.py`, served at
  `/api/permission_manager/permission-registry/` — the exact path HRM's
  `reconcile_permissions` pulls from every sibling service. ERP answers the
  same endpoint from its decorator registry; this service has no decorators to
  read, because the gate is one feature for the whole assistant, so the
  declaration is explicit.
* **Created** by HRM: `manage.py reconcile_permissions --service nexora_ai`.
  HRM must have `{DEV,PROD}_NEXORA_AI_BASE_URL` set — wired in HRM's `dev.py`,
  `prod.py` and `true_test.py` (not `test.py`: the unit suite must not depend
  on this service being up).
* **Enforced** by `authentication/permissions.py::HasNexoraAIAccess` on every
  DRF endpoint, and by `user_has_ai_access` called by hand in
  `ConversationStreamView` — which has no permission classes, being a plain
  async Django view. That hand-written check is the one that will be forgotten;
  `tests/access/` covers it separately for that reason.
* **Asked** through `authentication/permission_client.py`, cached like a token
  validation.

Three things worth keeping straight:

**HRM must be asked about a person by username or employee id, never by
`user.id`.** Its `_resolve_user` tries username, employee id, then an *integer*
pk — and its user pk is a UUID, so a UUID argument raises inside the int
conversion and resolves to nobody. The gate would deny everyone and log
nothing useful.

**"HRM is down" is a 503, never a 403.** A 403 tells people they have lost
access they still hold and makes the frontend hide the feature. The client
keeps HRM's last answer under a longer grace key and repeats it — whatever it
was, allow *or* deny — rather than inventing one.

**A reply we cannot read must not be cached as False.** A 404 from HRM is a
real "no" (it does not know that user); anything else non-200, or a 200 whose
body lacks `has_permission`, raises instead.

Hiding the button in the frontend (`src/hooks/useNexoraAIAccess.js`) is a
courtesy. It secures nothing — a hidden button is still a reachable URL.

---

## 4. Conversation storage

Long-lived sessions without unbounded growth in the database or the prompt:

- **Writes are per turn, not per token.** Streaming text accumulates in memory
  and is written once on completion.
- **Indexes match the only two queries that exist**: the sidebar
  (`user_id, status, -last_message_at`) and one thread in order
  (`conversation, created_at`). `message_count` is denormalised because the
  compaction trigger reads it every turn.
- **Rolling compaction.** Past `CONVERSATION_COMPACT_AFTER_MESSAGES` turns, a
  Celery task folds older ones into `Conversation.summary` and advances
  `summary_through`. The prompt carries that summary plus the most recent turns,
  so cost stops growing with thread length. **Nothing is deleted** — users still
  scroll back through real messages; only what the *model* sees is compacted.
  Idempotent and restartable.
- **Retention.** `purge_expired_conversations` is the only thing that bounds the
  tables absolutely.

A conversation *is* the session. No server-side session state; the browser
remembers the last id, so resuming works from another device.

---

## 5. Streaming

SSE from an async view, served by **uvicorn**. Under a sync server each
generation holds a worker for its full duration and a handful of simultaneous
conversations is an outage. Running it under `manage.py runserver` works for
development but is WSGI — prefer uvicorn even locally.

Non-obvious details already handled, do not remove:

- `X-Accel-Buffering: no`, or nginx buffers the whole reply and the streaming
  UI becomes a spinner.
- A disconnect is a **cancellation, not a loss**: partial text is saved.
- The browser cannot use `EventSource` (GET only, no custom headers), so it
  POSTs with `fetch` and parses frames itself.

---

## 6. LLM providers

Chosen by name; nothing above `agent/providers/` knows which is configured.

| Provider | Covers |
|---|---|
| `ollama` (default) | Self-hosted, native `/api/chat` |
| `openai_compatible` | OpenAI, vLLM, LiteLLM, Together, Groq, Ollama's `/v1` |
| `echo` | No model; streams input back. Tests and UI work without a model server. |

Add one: subclass `LLMProvider`, implement `stream_chat` and `health`, call
`register_provider`. An Anthropic provider should use the official `anthropic`
SDK, not hand-rolled HTTP.

---

## 7. Frontend (in the Nexora Frontend repo)

The panel **docks** on wide screens — the topbar and `.page-content` give up a
column (`body.nexora-ai-docked`) and the user keeps working with it open. No
scrim, nothing blocked.

**The dock breakpoint is 1440px and it was measured, not guessed.** Bootstrap's
grid keys off viewport width, not the width a column actually has, so shrinking
`.page-content` does not make the dashboard reflow — it squeezes it. Below
~860px of content the dashboard visibly breaks (names wrap mid-word, the
calendar card clips). 860 + 260 sidebar + 320 panel = 1440. Below that, the same
markup falls back to an overlay with a scrim.

> Making it dock on smaller laptops is a job for the dashboard widgets — they
> would need to respond to their container rather than the window — not for this
> panel. Do not just lower the breakpoint.

Model output is rendered as **text** in a `pre-wrap` block, never as markup. It
is untrusted input.

---

## 8. Commands

```bash
uvicorn nexora_ai.asgi:application --port 8100 --reload
celery -A nexora_ai worker -l info
celery -A nexora_ai beat -l info

python manage.py check_mesh              # do HRM and ERP accept our signature
python manage.py register_ai_schedules   # create/refresh periodic tasks

PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test \
  python manage.py test tests
```

Tests never touch the network — `nexora_ai/test_runner.py` replaces the HTTP
session with one that refuses.

Redis database allocation across the whole suite is in
`nexora_ai/redis_config.py`. Keep it current; it is the only written record.

Fuller architecture, the auth contract and the deploy runbook:
[`_README_DOCS/NEXORA_AI.md`](_README_DOCS/NEXORA_AI.md).
