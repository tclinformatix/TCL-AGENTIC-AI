# Nexora AI — architecture

Written for: engineers working on the Nexora suite who will extend, operate or
debug this service.

---

## 1. What this service is, and what it deliberately is not

Nexora AI is a satellite of the Nexora mesh. It stores conversations and runs
the agent. It has **no user table, no employee table, no company table**, and
adding one would be a mistake: HRM is the only system in the suite that decides
who someone is and what they may do, and a local copy is wrong the moment
somebody is transferred.

Two consequences run through the whole codebase:

- Identity arrives as a dict from HRM's token-validation endpoint, wrapped in
  `NexoraUser`. It is immutable; no code here can "fix up" a permission.
- Anything done for a person is done **as** that person — their token travels
  with every downstream call.

---

## 2. Authentication

### The mesh signature

Every service-to-service call in the suite proves itself the same way. Three
headers, and an HMAC over a string built from two of them plus the body:

```
X-Service-Name       nexora_ai
X-Timestamp          1700000000
X-Service-Signature  HMAC-SHA256(secret, "nexora_ai:1700000000:<body>")
```

This is not a new scheme — it is what HRM's `authentication/utils/service_auth.py`
and ERP's `sync_consumer/authentication.py` already verify in production.
`authentication/signing.py` is the single implementation on this side, used in
both directions.

Two properties are load-bearing:

- **The body is inside the signature.** Sign the exact bytes you send. The
  gateway serialises once for this reason.
- **The timestamp is inside the signature,** and freshness is compared as an
  absolute difference, so a replayed request *and* a clock running ahead are
  both refused.

`tests/service_auth/reference.py` reimplements HRM's and ERP's verifiers by
hand rather than importing ours, so the suite proves interoperability rather
than self-consistency. **If a change there is needed to keep tests green, that
change must ship in HRM and ERP first.**

### Which secret

| Signing mode | Secret | Used by |
|---|---|---|
| `shared` (default) | `SERVICE_AUTH_SECRET` | HRM's token validation, HRM's `ServiceAuthentication`, ERP's `sync_consumer` — i.e. essentially everything |
| `pair` (opt in per call) | `SERVICE_SECRET_NEXORA_AI_TO_<TARGET>` | Only endpoints built on HRM's `microservice_auth` app |

Passing `pair` to an endpoint expecting the shared secret produces a 401 that
explains nothing, which is why it is per call rather than a global mode.

### The three directions

**Browser → Nexora AI.** `Authorization: Bearer <HRM JWT>`.
`HRMAuthenticationMiddleware` validates it with HRM and attaches a `NexoraUser`.
Cached in two tiers — a ~30s per-process cache in front of a ~5min Redis cache
— and **never past the token's own expiry**, so a cache can shorten latency but
never extend a session.

**Nexora AI → HRM/ERP.** `service_gateway.client` signs the call *and* forwards
the user's own JWT. HRM and ERP therefore apply that person's permissions and
refuse exactly what they would refuse if the person had clicked the button
themselves. **This service cannot become a way around a permission** — not by
accident, and not by a tool being written carelessly later.

**HRM/ERP → Nexora AI.** `authentication/service_auth.py` verifies the
signature. These endpoints are gated on `IsMeshService`, not `IsAuthenticated`,
because the latter would also accept a logged-in person.

### Configuration that must agree across three repos

| | Nexora AI | HRM | ERP |
|---|---|---|---|
| `SERVICE_NAME` | `nexora_ai` | `hrm` | `erp_service` |
| `ALLOWED_SERVICES` | `["hrm","erp_service"]` | must include `nexora_ai` | must include `nexora_ai` |
| `SERVICE_AUTH_SECRET` | identical in all three | | |

After changing any of them: `python manage.py check_mesh`.

---

## 3. Conversation storage

A chat table grows without bound, and a naive design throttles the database
twice: once by writing constantly, once by reading ever-longer histories to
build ever-longer prompts. Four things prevent that.

**Writes are per turn, not per token.** A streaming reply is accumulated in
memory and written once on completion. A row or an `UPDATE` per token would be
thousands of writes for one answer.

**Reads are indexed for the queries that exist** — the sidebar
(`user_id, status, -last_message_at`), one thread in order
(`conversation, created_at`), and the retention sweep
(`user_id, last_message_at`). None is ever a sort over a growing table.
`message_count` is denormalised because the trigger check reads it every turn.

> The sidebar index cannot serve the retention sweep: `status` sits between the
> two columns it needs, so one user's rows are grouped by status before they
> are ordered by age — and retention does not care about status. Hence the
> third index rather than a reuse of the first.

**Old turns are compacted, not re-read.** Past
`CONVERSATION_COMPACT_AFTER_MESSAGES` turns, a Celery task folds the older ones
into `Conversation.summary` and advances `summary_through`. The prompt then
carries that summary plus the most recent `CONVERSATION_KEEP_RECENT_MESSAGES`
turns verbatim, so **prompt cost stops growing with thread length** while the
model still knows what the conversation has been about.

> Nothing is deleted. The user still scrolls back through their real messages —
> only what the *model* is shown gets compacted. Compaction is idempotent and
> restartable: it recomputes from `summary_through` forward.

**Whole threads expire**, under two rules that answer different questions.

`purge_expired_conversations` bounds the *tables*: anything idle past
`CONVERSATION_RETENTION_DAYS` (180) goes, whoever owns it.

`purge_idle_conversations_over_cap` bounds one *person's* history. Past
`CONVERSATION_MAX_PER_USER` (100) threads, their longest-idle ones are deleted
— but only those that have also gone untouched for `CONVERSATION_IDLE_DAYS`
(60). **Both conditions are load-bearing.** Age alone would delete a
two-month-old thread from someone who has nine, which is a thread they still
open; count alone would delete this morning's thread because they had a busy
week. Only the surplus goes, longest-idle first, so the newest 100 survive
whatever their age — and a person with 120 threads all used this week stays at
120, because the sweep has nothing it is allowed to take.

"Idle" is `last_message_at`, which only a real turn moves. Renaming or
archiving a thread does not rescue it: the question is whether it is still
*used*.

Both delete in batches so a first run against a long-neglected database does
not take one enormous lock, and both unlink the attachments' files as well as
their rows — a `FileField` row disappearing leaves its bytes on disk forever.

### Naming a thread

A new thread is named from its opening question by a Celery task, because
nobody should wait on a model call for a sidebar label. A person can rename one
with `PATCH /api/nexora-ai/conversations/<id>/`, which accepts a title and
nothing else.

`title_source` (`auto` | `user`) is what makes a rename stick, and it is not
redundant with "does it have a title". Titling is queued *after* a turn
completes, so it lands after a rename; a check for an empty title would let the
model overwrite the name someone chose. The task refuses `title_source='user'`
and writes conditionally, so a rename arriving mid-generation still wins.
Clearing the title resets it to `auto` and re-queues naming.

### Sessions and resuming

A conversation *is* the session — there is no separate concept and no
server-side session state. The panel remembers the last conversation id in
`localStorage` and reopens it; a resumed conversation therefore works from
another device and survives a restart. Deleting a thread archives it rather
than destroying it: clearing a sidebar is not a request to destroy the record
of what someone was told.

### Knowing who is asking

Every turn carries a short system block naming the caller — their name, job
title, department, company, joining date, and today's date. It comes from HRM's
`/api/auth/get-user-details/`, fetched **with the caller's own token** (the one
profile endpoint an ordinary employee may call about themselves, and the reason
this cannot be used to read a colleague's record) and cached for six hours
behind the same local-dict → Redis layering token validation uses.

It is built to be invisible when it fails and cheap when it works:

* A failed or slow lookup is **no block**, never an error — 4-second timeout,
  no retries, every exception swallowed.
* Opening the panel queues `warm_user_profile`, so the cache is warm before
  anyone finishes typing. The token reaches that task as a vault handle.
* The fields carried are an allowlist. HRM's response also holds date of birth,
  blood group, gender and phone numbers; none of them help answer a question
  about work, and all of them would be paid for in tokens on every turn.
* The block ends with an explicit instruction to use the facts only where they
  change the answer. Without it, a model opens every reply by reciting the
  user's job title back to them.

---

## 4. Streaming, and why ASGI

The chat endpoint returns `text/event-stream` and stays open for the length of
a generation — seconds, sometimes tens of seconds. Under a synchronous server
that holds a worker for every one of those seconds, and a handful of
simultaneous conversations is an outage. Under ASGI the same wait costs an idle
coroutine. **This is why the service runs under uvicorn, and it is not a matter
of taste.**

`ConversationStreamView` is a plain async Django view, not DRF: DRF 3.17 has no
async handler support, so an async generator inside an `APIView` only appears to
work. Authentication still comes from the same middleware every other endpoint
uses.

Two non-obvious details:

- `X-Accel-Buffering: no`, or nginx buffers the whole reply and delivers it at
  the end — turning a streaming UI back into a spinner that looks like an
  application bug.
- A disconnect is a **cancellation, not a loss**: the partial text is saved and
  the turn marked `cancelled`.

The browser cannot use `EventSource` (GET only, no custom headers), so it POSTs
with `fetch` and reads the body as a stream. See `src/utils/nexoraAiApi.js`.

---

## 5. Swapping the model backend

Nothing above `agent/providers/` knows which backend is configured.

```env
LLM_PROVIDER=openai_compatible
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=...
LLM_MODEL=...
```

| Provider | Covers |
|---|---|
| `ollama` (default) | Self-hosted Ollama, native `/api/chat` |
| `openai_compatible` | OpenAI, vLLM, LiteLLM, Together, Groq, Ollama's `/v1` |
| `echo` | No model at all; streams the input back. For tests and for exercising the UI without a model server. |

**"OpenAI-compatible" is a family, not a specification.** The backends agree
about the response and disagree about the request, so `openai_compatible`
*learns* what a particular server will not accept, from the 400 it sends back,
and re-sends. Three quirks are known, all of them OpenAI's own newer models:
`max_tokens` must be `max_completion_tokens`; `temperature` must be left at the
default; function tools on `/v1/chat/completions` need `reasoning_effort: none`
(the alternative OpenAI names is `/v1/responses`, a different request and
response shape that would be its own provider). Discovery costs one request per
quirk per process. A hardcoded table of model → dialect would be wrong the week
after it was written, which is the same reasoning as the tier table in
`agent/budget.py`.

Two further differences are settled in `normalise_messages`, not by adapting,
because they are structural: a replayed tool call's `arguments` go to OpenAI as
a JSON **string** and to Ollama as an object, and a `role: tool` turn needs a
`tool_call_id` for OpenAI while Ollama pairs by name. Both only appear on the
round *after* a tool returns, so neither is visible until the assistant does
something useful.

**Rate limits are answered with a time, not a shrug.** Two ceilings sit in
front of the assistant and they are wildly different lengths: this service's
own per-person send rate (`THROTTLE_CHAT`, default 30/min) clears in seconds,
while the provider's quota can be most of a day — a hosted free tier is 50
requests. Both refuse with `Retry-After` and a `retry_after` in the body, the
SSE `error` event carries it, and the panel counts down and shuts the composer
until it passes. A 429 whose countdown is under about four seconds is waited
out inside the provider instead, since a per-minute cap that refills in two
seconds is not worth telling anybody about.

The per-person ceiling lives in `conversations/throttling.py` rather than in
DRF, because `ConversationStreamView` is a plain async Django view — it has to
be, for SSE under ASGI — and DRF's throttle classes never ran on it. The rate
was therefore applied to the scripted endpoint nobody calls and not to the
streaming one everybody does. Both now read the same `nexora_ai_chat` rate.

**Adding one** — subclass `LLMProvider`, implement `stream_chat` and `health`,
call `register_provider`. Nothing else changes.

> An Anthropic provider is the obvious next one and is deliberately not written
> yet: it should use the official `anthropic` SDK rather than hand-rolled HTTP,
> and adding that dependency to a service configured for a local model would be
> carrying weight nobody is using. When wanted it is one file —
> `pip install anthropic`, an `AnthropicProvider` whose `stream_chat` wraps
> `client.messages.stream(...)`, one `register_provider` call.

---

## 6. Keeping the server calm

| Concern | What does it |
|---|---|
| A slow HRM taking us down with it | Circuit breaker per service, per process. 5xx trips it; **4xx does not** — a permission denial must not take a healthy HRM out of service for everyone. |
| Retry storms | Only idempotent verbs retry. A failed POST may have been applied before the connection dropped — retrying one risks approving a leave request twice. |
| Auth traffic to HRM | Two-tier cache, bounded by token expiry. |
| Prompt cost growing forever | Context cap + rolling compaction (§3). |
| Big files blocking replies | Extraction is a Celery task, optionally on its own queue (`CELERY_FILES_QUEUE`). |
| Workers hoarding tasks | `prefetch_multiplier=1`, `acks_late`, `max_tasks_per_child=200`. |
| Redis down | Cache set to `IGNORE_EXCEPTIONS`; token validation falls back to asking HRM. Slower, still correct. |

Redis database allocation across the whole suite is documented in
`nexora_ai/redis_config.py` — keep it current, it is the only written record.

---

## 7. Deploying

`.github/workflows/deploy.yml`, on push to `production`, mirroring HRM's.

The server needs, once:

- `/root/app/nexora/backend/nexora.ai` with a `venv` and a filled-in `.env`
- systemd `nexora.ai.service` (`/etc/systemd/system/nexora.ai.service`) running
  **uvicorn** (`nexora_ai.asgi:application`) on `127.0.0.1:8100`, not gunicorn
- supervisor programs `nexora-ai-celery-worker` and `nexora-ai-celery-beat`
  (`/etc/supervisor/conf.d/nexora.ai.conf`)
- nginx for `ai-api.tclinformatix.com`, with **`proxy_buffering off`** on the
  chat route — otherwise SSE is buffered and nothing streams
- a DNS A record for `ai-api.tclinformatix.com`, then `certbot --nginx`
- GitHub secrets: `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`, `VPS_PORT`

The deploy pulls with the run's own `GITHUB_TOKEN`, so the server's clone needs
no GitHub credentials of its own.

One deliberate difference from HRM's workflow: this runs
`makemigrations --check --dry-run` and **fails** if a model changed without its
migration committed. HRM runs `makemigrations` on the server, which generates
migrations that exist only on that box — so the next developer to run it locally
produces a conflicting one.

`register_ai_schedules` runs on every deploy because `django_celery_beat` reads
its schedule from the database: a periodic task exists only if something creates
the row. Two of HRM's had never been created in production and the jobs they
drive had silently never run.

---

## 8. Ops commands

```bash
python manage.py check_mesh            # can we reach HRM and ERP, do they accept us
python manage.py register_ai_schedules # create/refresh periodic tasks
curl .../health/                       # liveness: this process only
curl .../health/ready/                 # readiness: + database
curl .../health/mesh/                  # model backend + breaker state (slow; not for polling)
```

`/health/` deliberately does **not** consult HRM: a probe that did would take
this service out of rotation whenever HRM hiccuped, turning one service's bad
minute into two services' outage.

`register_ai_schedules` is part of the deploy and must be run after adding a
periodic task. django_celery_beat reads its schedule from the database, so a
task nobody registered simply never runs — silently, with nothing to alert on.
HRM lost two jobs that way for months.

---

## 9. Acting, not just answering

The assistant can change records in HRM. The rule that makes that safe is one
sentence: **the model can cause a question to be asked, and only a person can
cause a write.**

A write tool supplies a `preview` beside its `handler`. The model's call runs
the preview, which returns a *card* — a structured description of exactly what
would happen — and nothing is written. The user clicks; that reaches
`POST /conversations/<id>/interactions/<iid>/respond/`, which loads the stored
row and runs the handler through `agent/tools/confirmed.py`, with no model
anywhere in the path.

```
model calls apply_for_leave
  |
  v
executor -> spec.preview  ->  PROPOSED + a card        (nothing written)
  |                             |
  |                             v
  |                        PendingInteraction row
  |                        payload  -> the browser
  |                        tool_name + arguments -> stay here
  v
user clicks "Submit"
  |
  v
/interactions/<id>/respond/  ->  confirmed.execute_confirmed
       re-resolve access, re-check scope, then spec.handler   (written)
  |
  v
one toolless model pass, narrating a ledger that holds the real result
```

Four properties worth knowing:

**The tier does not gate writing.** `budget.allow_proposals` is true at every
tier, including the 3B model this runs on today, because what a small model is
trusted with is the wording of a question — a badly worded one is declined, not
obeyed. `allow_direct_writes` (a write with no confirmation) is false at every
tier including the best one. What the budget table scales is how much one card
may ask for: one field on `minimal`, eight on `advanced`.

**A response cannot name an action.** The card is split in half: `payload`
crosses to the browser, `tool_name` and `arguments` do not. A click says "the
user picked the option labelled `submit`" and there is no shape it could take
that would say anything else.

**The numbers on a card are the far side's.** A leave card carries HRM's own
preview — the real day count with the company's holidays applied, and the
balance for each calendar year the leave touches. That is what makes a
confirmation worth reading rather than a restatement of the request.

**The honesty machinery still applies, and now cuts both ways.** A `PROPOSED`
result is not evidence and not a write, so "I've applied it" is suppressed
exactly as before. Once a write really happens, the ledger holds it and
`ClaimGate` lets the sentence through. The layer built to catch the lie is what
certifies the truth.

Links work the same way. `agent/links.py` builds every href in Python, relative,
from an id HRM returned; the model never writes a URL, so it cannot link to a
record that does not exist. The frontend renders them as chips beside the reply,
leaving the "never render model output as markup" rule intact.

Full detail, and the mistakes behind each decision, in `CLAUDE.md` §3f.
