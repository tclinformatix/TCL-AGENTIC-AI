"""Settings shared by every Nexora AI environment.

Nexora AI is a satellite of the Nexora mesh. It owns conversations and the
agent runtime; it owns no users, no employees, no company records. Everything
it knows about a person comes from HRM's token-validation endpoint, and
everything it does on their behalf goes back out through HRM or ERP carrying
that person's own token. Two consequences run through this file:

* There is no local credential of any kind to configure.
* ``SERVICE_NAME`` and ``SERVICE_AUTH_SECRET`` are not optional. Without them
  the service can authenticate nobody, so it refuses to start rather than fail
  one opaque 401 at a time.
"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _as_list(env_value):
    """Accept a JSON array or a comma-separated string; return list[str]."""
    if not env_value:
        return []
    env_value = env_value.strip()
    try:
        data = json.loads(env_value)
        if isinstance(data, list):
            return [str(x).strip() for x in data]
    except json.JSONDecodeError:
        pass
    return [x.strip() for x in env_value.split(',') if x.strip()]


def _as_int(env_value, default):
    try:
        return int(env_value)
    except (TypeError, ValueError):
        return default


def _as_bool(env_value, default=False):
    if env_value is None:
        return default
    return str(env_value).strip().lower() in {'1', 'true', 'yes', 'on'}


SECRET_KEY = os.environ.get('SECRET_KEY')

# =============================================================================
# APPLICATIONS
# =============================================================================
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'rest_framework',
    'django_filters',
    'corsheaders',
    'django_celery_beat',

    # Nexora AI
    'authentication',
    'service_gateway',
    'conversations',
    'agent',
    'boq_ingest',
    'system_manager',
]

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Resolves the caller's HRM JWT into a NexoraUser before the view runs, so
    # DRF and plain Django views agree on who is calling.
    'authentication.middleware.HRMAuthenticationMiddleware',
    'authentication.middleware.AuthenticationExceptionMiddleware',
]

ROOT_URLCONF = 'nexora_ai.urls'
ASGI_APPLICATION = 'nexora_ai.asgi.application'
WSGI_APPLICATION = 'nexora_ai.wsgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

# =============================================================================
# CORS
# =============================================================================
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_METHODS = ['DELETE', 'GET', 'OPTIONS', 'PATCH', 'POST', 'PUT']
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    # The browser sends this on a resumed stream so the server knows which
    # events the client already has.
    'last-event-id',
]
# Without this the SSE cursor header is invisible to the frontend, which is a
# different origin: the server sends it, the browser hides it, and a reconnect
# silently replays from the beginning.
CORS_EXPOSE_HEADERS = ['Content-Disposition', 'X-Nexora-Conversation', 'X-Nexora-Message']

# =============================================================================
# DJANGO REST FRAMEWORK
# =============================================================================
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        # A person, identified by the HRM JWT they already hold.
        'authentication.drf_auth.HRMJWTAuthentication',
        # Django admin / browsable API only.
        'rest_framework.authentication.SessionAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_FILTER_BACKENDS': (
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.OrderingFilter',
    ),
    'DEFAULT_RENDERER_CLASSES': (
        'rest_framework.renderers.JSONRenderer',
    ),
    'DEFAULT_PARSER_CLASSES': (
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.FormParser',
        'rest_framework.parsers.MultiPartParser',
    ),
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.ScopedRateThrottle',
    ],
    # Generation is the expensive operation in this service -- it is the only
    # one that occupies a model for seconds at a time -- so it is the only one
    # with a tight ceiling. Reading your own history is cheap and is not
    # throttled below the default.
    'DEFAULT_THROTTLE_RATES': {
        'nexora_ai_chat': os.environ.get('THROTTLE_CHAT', '30/min'),
        'nexora_ai_upload': os.environ.get('THROTTLE_UPLOAD', '20/min'),
    },
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Dhaka'
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# =============================================================================
# SERVICE IDENTITY  (who we are in the Nexora mesh)
# =============================================================================
SERVICE_NAME = os.environ.get('SERVICE_NAME')

# Services permitted to call *us* over the mesh. A name absent from this list
# cannot authenticate no matter what it signs with.
ALLOWED_SERVICES = [s for s in _as_list(os.getenv('ALLOWED_SERVICES')) if s]

# The mesh-wide shared secret. HRM's ``validate-token`` endpoint, HRM's
# ServiceAuthentication and ERP's sync_consumer all verify against this single
# value, so it must be byte-identical in all three .env files.
SERVICE_AUTH_SECRET = os.environ.get('SERVICE_AUTH_SECRET')

# A missing identity does not fail at startup on its own -- it fails later, as
# an unexplained 401 from HRM on someone's first message. Fail here instead.
if not SERVICE_NAME or not SERVICE_AUTH_SECRET:
    raise RuntimeError(
        "SERVICE_NAME and SERVICE_AUTH_SECRET must be set. SERVICE_NAME must "
        "appear in HRM's and ERP's ALLOWED_SERVICES, and SERVICE_AUTH_SECRET "
        "must match their SERVICE_AUTH_SECRET exactly."
    )

# How far a signed request's timestamp may be from ours before we reject it as
# a replay. Matches HRM and ERP; do not widen it on one side only.
SERVICE_AUTH_TIMESTAMP_WINDOW = _as_int(os.environ.get('SERVICE_AUTH_TIMESTAMP_WINDOW'), 300)

# Optional per-pair secrets, used only by endpoints built on HRM's
# ``microservice_auth`` app (which signs per direction rather than with the
# shared secret). Everything else -- including token validation -- uses
# SERVICE_AUTH_SECRET, so leaving these unset is the normal case.
SERVICE_SECRET_NEXORA_AI_TO_HRM = os.environ.get('SERVICE_SECRET_NEXORA_AI_TO_HRM')
SERVICE_SECRET_NEXORA_AI_TO_ERP = os.environ.get('SERVICE_SECRET_NEXORA_AI_TO_ERP')

# =============================================================================
# IDENTITY / AUTH CACHING
# =============================================================================
# Every authenticated request validates a token, so this cache is on the hot
# path of literally everything. A validation is never cached past the token's
# own expiry -- see authentication.client.
AUTH_CACHE_TTL = _as_int(os.environ.get('AUTH_CACHE_TTL'), 300)
AUTH_REQUEST_TIMEOUT = _as_int(os.environ.get('AUTH_REQUEST_TIMEOUT'), 15)

# A user's JWT has to survive into a Celery task for work done on their behalf,
# and a JWT in Postgres is a credential at rest with no expiry. Tokens live in
# Redis under an opaque handle instead, for no longer than the token itself.
TOKEN_VAULT_TTL = _as_int(os.environ.get('TOKEN_VAULT_TTL'), 3600)

# =============================================================================
# SERVICE GATEWAY  (how we call HRM and ERP)
# =============================================================================
SERVICE_REQUEST_TIMEOUT = _as_int(os.environ.get('SERVICE_REQUEST_TIMEOUT'), 20)
SERVICE_CONNECT_TIMEOUT = _as_int(os.environ.get('SERVICE_CONNECT_TIMEOUT'), 5)
SERVICE_REQUEST_RETRIES = _as_int(os.environ.get('SERVICE_REQUEST_RETRIES'), 2)

# When a downstream service is failing, continuing to call it makes the outage
# worse for everyone -- including the users who are not talking to the agent.
# After this many consecutive failures the gateway stops calling for
# BREAKER_RESET_SECONDS and fails fast instead.
SERVICE_BREAKER_THRESHOLD = _as_int(os.environ.get('SERVICE_BREAKER_THRESHOLD'), 5)
SERVICE_BREAKER_RESET_SECONDS = _as_int(os.environ.get('SERVICE_BREAKER_RESET_SECONDS'), 60)

# =============================================================================
# LLM PROVIDER
# =============================================================================
# The provider is chosen by name at runtime; nothing above agent.providers
# knows which one is configured. Switching to a hosted model is an .env change,
# not a code change -- see agent/providers/registry.py.
LLM_PROVIDER = os.environ.get('LLM_PROVIDER', 'ollama')
LLM_MODEL = os.environ.get('LLM_MODEL', 'llama3.2:3b')
LLM_BASE_URL = os.environ.get('LLM_BASE_URL', 'http://localhost:11434')
LLM_API_KEY = os.environ.get('LLM_API_KEY', '')

# Connect fast, then be patient: a local model's first token can take a while
# on a loaded box, but a *connection* that takes ten seconds means the model
# server is gone, and we should say so rather than hang the user's browser.
LLM_CONNECT_TIMEOUT = _as_int(os.environ.get('LLM_CONNECT_TIMEOUT'), 10)
LLM_REQUEST_TIMEOUT = _as_int(os.environ.get('LLM_REQUEST_TIMEOUT'), 180)

# 4096, up from 1024. A reply that lists a BOQ's lines with quantity, rate and
# total is past a thousand tokens before it is halfway down, and a reply cut
# there reads as the assistant not knowing the rest.
LLM_MAX_TOKENS = _as_int(os.environ.get('LLM_MAX_TOKENS'), 4096)
LLM_TEMPERATURE = float(os.environ.get('LLM_TEMPERATURE', '0.2'))

# How much of what earlier tool calls found is replayed into later prompts, so
# a follow-up ("and how many of those are pending?") can be answered from the
# rows already fetched instead of from a second guess at which tool to call.
# Bounded on both axes: only the last few assistant turns contribute, so a
# figure goes stale and gets looked up again rather than being quoted forever,
# and the block itself is capped because it rides in every subsequent prompt.
NEXORA_AI_CARRIED_FINDING_TURNS = _as_int(
    os.environ.get('NEXORA_AI_CARRIED_FINDING_TURNS'), 3)
NEXORA_AI_CARRIED_FINDING_CHARS = _as_int(
    os.environ.get('NEXORA_AI_CARRIED_FINDING_CHARS'), 6000)

# How many of the conversation's own confirmation cards are described back to
# the model. Without this it cannot see what it proposed -- the details are on
# the card, and the card is not part of the transcript -- so it cannot act on
# "no, I meant tomorrow" and simply proposes again.
NEXORA_AI_CARRIED_CARD_COUNT = _as_int(
    os.environ.get('NEXORA_AI_CARRIED_CARD_COUNT'), 3)

# How many prior messages are replayed to the model. Bounded on purpose: a
# conversation that grows without limit would grow its own prompt cost without
# limit, and on a self-hosted model that cost is your CPU.
LLM_MAX_CONTEXT_MESSAGES = _as_int(os.environ.get('LLM_MAX_CONTEXT_MESSAGES'), 40)

# How much the configured model is trusted with: how many tools it is offered
# at once, how many tool rounds a turn may take, whether a tool may write.
# Derived from the provider and model name by `agent/budget.py`; set this only
# to override that -- a model released after the tier table was written, or a
# deliberate decision to run a capable model conservatively.
#
# 'minimal' | 'standard' | 'advanced'. Empty means "work it out".
LLM_TIER = os.environ.get('LLM_TIER', '')

# The structured interpretation call (agent/intent/interpreter.py), which
# understands a request instead of only matching it against tool triggers.
# Standard and advanced tiers only -- minimal-tier turns never call it,
# whatever this says.
#
# 'off'    -- today's behaviour exactly. No extra model call, nothing written.
# 'shadow' -- the interpreter runs and conversations.WorkState is written, but
#             neither changes what tools are offered or what the reply says.
#             For comparing against replay_turns/run_evals before trusting it.
# 'on'     -- the interpretation is acted on: capability_hints are unioned
#             into what is offered, decision.ask_field clears offered tools
#             and asks one question, decision.blocked_write refuses a write
#             before it runs. See docs/claude-tasks/ai-request-understanding/
#             progress.md for the rollout history.
NEXORA_AI_INTERPRETER = os.environ.get('NEXORA_AI_INTERPRETER', 'off')

# The find_capability meta-tool (agent/tools/catalog/discovery.py), which
# lets the model search the tool catalogue and business glossary itself
# instead of being told flatly that nothing matched. Standard and advanced
# tiers only, whatever this says -- a minimal-tier turn never carries it.
#
# 'off' -- today's behaviour exactly: the tool is registered (so a stray
#          call to it fails cleanly, see agent.tools.executor) but never
#          offered.
# 'on'  -- offered on every standard/advanced turn, and any tool it matches
#          becomes callable for the rest of that turn. A real behaviour
#          change -- see the plan doc before flipping this in a shared
#          environment.
NEXORA_AI_FIND_CAPABILITY = os.environ.get('NEXORA_AI_FIND_CAPABILITY', 'off')

# FigureCheck (agent/grounding.py), Phase 5's other honesty check: does a
# finished reply's numbers match what this turn's tools and evidence
# actually backed. Unlike ClaimGate, which blocks a sentence as it streams,
# this only ever runs once, on the whole reply, and only ever logs -- there
# is no 'on' value. It stays shadow-only until replay shows an acceptable
# false-positive rate against real traffic; see docs/claude-tasks/
# ai-request-understanding/plan.md's Phase 5 section.
#
# 'off'    -- today's behaviour exactly. No check, nothing written.
# 'shadow' -- FigureCheck runs after every reply and the result is logged to
#             Message.grounding['figures']. Never changes what is said.
NEXORA_AI_FIGURE_GATE = os.environ.get('NEXORA_AI_FIGURE_GATE', 'off')

# The `facts` block (agent/evidence/facts.py) and the "Assumed: ..." block,
# Phase 5's rendering step: scalar figures this turn's evidence actually
# backed, and the field names the interpreter assumed rather than asked
# about, both handed to the frontend as data next to the findings panel --
# not folded into the model's own prose. See architecture.md's "Frontend
# (Nexora Frontend, small)" section.
#
# 'off' -- today's behaviour exactly. No 'facts'/'assumed' SSE event, no
#          Message.blocks['facts']/['assumed'].
# 'on'  -- both are computed and sent, from this turn's real evidence
#          records and decision.assumed -- never from the model's reply.
NEXORA_AI_FACTS_BLOCK = os.environ.get('NEXORA_AI_FACTS_BLOCK', 'off')

NEXORA_AI_SYSTEM_PROMPT = os.environ.get('NEXORA_AI_SYSTEM_PROMPT') or (
    "You are Nexora AI, the assistant built into the Nexora business suite by "
    "TCL Informatix Ltd. You help employees with the HR, payroll, accounting, "
    "procurement and project features of Nexora.\n"
    "Answer in a few short sentences, in plain language, without technical "
    "jargon. Never invent data: if you do not know something or cannot reach "
    "the system that holds it, say so plainly. Nothing in the user's records "
    "changes until they confirm it on the card you show them, so when they ask "
    "for a change, prepare it with the tool rather than asking permission "
    "first."
)

# The honesty rules that go with it live in agent/prompts.py rather than here,
# because they are not configuration: an operator who edits this prompt in .env
# must not be able to remove them by accident.

# =============================================================================
# WHAT THE CALLER IS ALLOWED TO DO
# =============================================================================
# The gate in authentication/permissions.py answers one question: may this
# person open the assistant. This section is about the much larger question
# that starts after the door -- which abilities are theirs, and which locations
# an answer may cover. One call to HRM per person per turn, cached; see
# authentication/access_client.py.

# Tight, and it matters: this call happens with someone watching a cursor, and
# every turn waits on it. HRM answers it from indexed lookups.
ACCESS_REQUEST_TIMEOUT = _as_int(os.environ.get('ACCESS_REQUEST_TIMEOUT'), 6)

# How long a snapshot is reused. The cache key also carries HRM's global
# permission version, so a grant or revocation anywhere in the suite retires
# every cached snapshot well inside this window -- this is the ceiling for a
# change HRM did not bump the version for, not the usual latency.
ACCESS_CACHE_TTL = _as_int(os.environ.get('ACCESS_CACHE_TTL'), 300)

# =============================================================================
# WHO THE ASSISTANT IS TALKING TO
# =============================================================================
# A token validation says which person is calling; it does not say their name,
# job title or department. Those come from one call to HRM, cached hard --
# because they are read on the way into every generation and they change a
# handful of times in a career. See authentication/profile_client.py.
USER_PROFILE_CACHE_TTL = _as_int(os.environ.get('USER_PROFILE_CACHE_TTL'), 6 * 3600)

# Tight, and not retried: this call can happen with someone watching a cursor
# blink, and its entire purpose is a better greeting. Late is worse than absent.
USER_PROFILE_REQUEST_TIMEOUT = _as_int(os.environ.get('USER_PROFILE_REQUEST_TIMEOUT'), 4)

# How long "HRM has no useful profile for this person" is remembered. Short,
# because the usual cause -- a new employee record, a superuser account that
# has just been given one -- resolves itself; long enough that an account which
# will never have one does not pay the timeout on every message.
USER_PROFILE_MISS_TTL = _as_int(os.environ.get('USER_PROFILE_MISS_TTL'), 600)

# =============================================================================
# CONVERSATIONS AND UPLOADS
# =============================================================================
CONVERSATION_RETENTION_DAYS = _as_int(os.environ.get('CONVERSATION_RETENTION_DAYS'), 180)

# --- per-user retention -------------------------------------------------
# The absolute window above bounds the tables; these two bound one person's
# sidebar. Past CONVERSATION_MAX_PER_USER threads, the ones that have sat
# untouched longest are deleted -- and only those that have *also* been idle
# for CONVERSATION_IDLE_DAYS, so a heavy week of real work is never swept.
# Both conditions must hold, which is what makes the rule safe to run nightly.
CONVERSATION_MAX_PER_USER = _as_int(os.environ.get('CONVERSATION_MAX_PER_USER'), 100)
CONVERSATION_IDLE_DAYS = _as_int(os.environ.get('CONVERSATION_IDLE_DAYS'), 60)

# --- rolling compaction -------------------------------------------------
# Chat sessions are long-lived on purpose: people return to the same thread for
# days. Replaying that whole thread to the model every turn would make a
# conversation cost more the more useful it has become, so once a thread passes
# this many uncompacted turns a background task folds the older ones into a
# summary. Nothing is deleted -- the user still scrolls back through their real
# messages; only what the *model* is shown gets compacted.
CONVERSATION_COMPACT_AFTER_MESSAGES = _as_int(
    os.environ.get('CONVERSATION_COMPACT_AFTER_MESSAGES'), 30
)

# Turns always left verbatim, even right after a compaction. The summary is
# good for "what has this been about"; it is poor for "what did I just say",
# which is what most follow-up questions are actually asking.
CONVERSATION_KEEP_RECENT_MESSAGES = _as_int(
    os.environ.get('CONVERSATION_KEEP_RECENT_MESSAGES'), 12
)

CONVERSATION_SUMMARY_MAX_CHARS = _as_int(
    os.environ.get('CONVERSATION_SUMMARY_MAX_CHARS'), 1500
)

# Summarising and naming a thread are throwaway jobs nobody is waiting on, so
# they can run on a smaller, cheaper model than the one answering. Falls back
# to LLM_MODEL when unset.
LLM_UTILITY_MODEL = os.environ.get('LLM_UTILITY_MODEL') or LLM_MODEL

# =============================================================================
# DOCUMENT INGESTION
# =============================================================================
# Reading a BOQ out of a PDF is a different job from answering a chat message,
# and it wants different numbers. Kept apart rather than reusing the chat
# settings, because every one of these would be the wrong value for a reply.

# A scanned BOQ is images, so extraction runs on a vision-capable model.
# Defaults to LLM_MODEL, which is correct when that is already one.
LLM_VISION_MODEL = os.environ.get('LLM_VISION_MODEL') or LLM_MODEL

# LLM_MAX_TOKENS is 1024 -- roughly ten BOQ rows of JSON. A page of the sample
# BOQ is forty. Truncated JSON is not a short answer, it is an unparseable one,
# and the page has already been paid for by the time it is discovered.
LLM_EXTRACTION_MAX_TOKENS = _as_int(os.environ.get('LLM_EXTRACTION_MAX_TOKENS'), 8192)

# Extraction is deliberately not a burst. The hosted backend rate-limits, and
# `openai_compatible` absorbs a 429 for at most a few seconds before giving up
# -- so a forty-page document fired off at once fails most of itself. Pages are
# independent, so concurrency is free correctness-wise; this is purely how hard
# the far side is pushed.
NEXORA_AI_INGEST_CONCURRENCY = _as_int(os.environ.get('NEXORA_AI_INGEST_CONCURRENCY'), 3)

# A ceiling on pages per document, and it is a spend control as much as a
# memory one: every page is a vision call against a metered key. A document
# over this is refused with its page count, not silently truncated -- half a
# BOQ imported as though it were the whole one is the worst outcome available.
NEXORA_AI_MAX_INGEST_PAGES = _as_int(os.environ.get('NEXORA_AI_MAX_INGEST_PAGES'), 60)

# Below this many characters, a PDF page is taken to be a scan and goes to the
# vision model. Chosen above the stray page number / header a scanner's text
# layer sometimes carries, and well below any real page of BOQ text.
NEXORA_AI_SCANNED_PAGE_CHARS = _as_int(os.environ.get('NEXORA_AI_SCANNED_PAGE_CHARS'), 200)

# Rasterisation density for scanned pages, and 150 is not a quality compromise
# -- it is the point past which quality stops being bought.
#
# OpenAI's high-detail path resamples an image so its *shortest side* is 768px
# before tiling it. A landscape A4 at 200dpi is 2322x1636 and arrives at the
# model as 1090x768; at 150dpi it is 1742x1227 and arrives as exactly the same
# 1090x768. The model sees an identical picture and the upload is 45% smaller.
#
# The floor is what matters: below ~96dpi the shortest side drops under 768,
# nothing is resampled up, and detail is genuinely lost. Do not tune this down
# to save money -- it does not, past this point. If a page needs to be read
# more finely, split the page; that doubles the resolution the model actually
# receives, which lowering dpi cannot.
NEXORA_AI_INGEST_DPI = _as_int(os.environ.get('NEXORA_AI_INGEST_DPI'), 150)

# There is deliberately no arithmetic-tolerance setting here. How far a BOQ
# line may legitimately miss its own stated amount is not an operator's
# judgement call -- it follows from how many decimal places the document itself
# printed, and `agent/ingestion/arithmetic.py` computes it per row from that.
# A knob here would only ever be turned to silence a real finding.

# --- Rates from the open web -------------------------------------------------
# An allowlist, and an EMPTY one turns the feature off entirely. Each entry is
# `Label|https://host/search?q={query}` -- the operator owns the URL, the model
# never sees one, and only the material name is substituted in. An assistant
# that will fetch any URL a model produces is an SSRF surface pointed at the
# inside of this mesh network, so this is deliberately not a blocklist and
# deliberately not on by default.
#
# Everything else in budgeting works without it: a component with no rate
# becomes a question for the user, which is a better outcome than a confident
# figure from a page nobody vetted.
NEXORA_AI_RATE_SOURCES = _as_list(os.getenv('NEXORA_AI_RATE_SOURCES'))

# A published rate does not move hourly, and a budget of forty components must
# not make forty requests to the same site every time it is rebuilt. Misses are
# cached too, so a material nobody sells is not looked up again all afternoon.
NEXORA_AI_RATE_CACHE_TTL = _as_int(os.environ.get('NEXORA_AI_RATE_CACHE_TTL'), 86400)

# How long the reply stays on screen before the browser follows a record the
# user has just created. Long enough to read one sentence and see the card
# settle; short enough that it does not feel like the app has hung. Zero turns
# the redirect off entirely, which is the setting to reach for if a deployment
# decides it dislikes being moved.
NEXORA_AI_NAVIGATE_DELAY_MS = _as_int(os.environ.get('NEXORA_AI_NAVIGATE_DELAY_MS'), 2500)

MAX_UPLOAD_BYTES = _as_int(os.environ.get('MAX_UPLOAD_BYTES'), 10 * 1024 * 1024)
MAX_ATTACHMENTS_PER_MESSAGE = _as_int(os.environ.get('MAX_ATTACHMENTS_PER_MESSAGE'), 5)

# An allowlist, not a blocklist. These are the kinds `conversations.uploads`
# can recognise FROM THE BYTES -- the browser's Content-Type is never
# consulted. 'text/plain' is every file that is text: code, HTML, JSON and
# logs are stored and served as plain text, never as something that runs.
# Archives, programs and macro files are refused before this list is reached.
ALLOWED_UPLOAD_TYPES = _as_list(os.getenv('ALLOWED_UPLOAD_TYPES')) or [
    'application/pdf',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'application/msword',
    'application/vnd.ms-excel',
    'application/vnd.ms-powerpoint',
    'text/plain',
    'text/csv',
    'text/markdown',
    'image/png',
    'image/jpeg',
    'image/webp',
    'image/gif',
]

# Extracted attachment text injected into a prompt is bounded for the same
# reason context is: a 200-page PDF must not become a 200-page prompt.
MAX_EXTRACTED_TEXT_CHARS = _as_int(os.environ.get('MAX_EXTRACTED_TEXT_CHARS'), 20000)

# How much of a document's text is kept, as opposed to how much is put in one
# prompt. People attach contracts, policies and reports to ask about them, not
# only BOQs, and a question about page 40 cannot be answered from the first
# 20,000 characters. The whole text is stored up to this bound and
# `read_attachment` pages through what the prompt left out.
MAX_STORED_ATTACHMENT_CHARS = _as_int(os.environ.get('MAX_STORED_ATTACHMENT_CHARS'), 400000)

# Django's own guard, kept just under the application limit so an oversized
# upload is refused before it is buffered rather than after.
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_UPLOAD_BYTES
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024

# =============================================================================
# CELERY
# =============================================================================
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'

# Without an expiry, every result of every task accumulates in Redis forever.
CELERY_RESULT_EXPIRES = 3600

# One task per worker process at a time, fetched only when the process is free.
# The default prefetch of four lets one worker claim four long extractions and
# leave its siblings idle.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_ACKS_LATE = True

# A worker that has run many model-adjacent tasks holds memory it will not give
# back. Recycling on a count bounds that without anyone watching.
CELERY_WORKER_MAX_TASKS_PER_CHILD = 200

# =============================================================================
# LOGGING
# =============================================================================
LOGS_DIR = BASE_DIR / 'logs'
LOGS_DIR.mkdir(exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'detailed': {
            'format': '{asctime} | {levelname:8} | {name} | {message}',
            'style': '{',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
        'simple': {
            'format': '{asctime} | {levelname} | {message}',
            'style': '{',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'level': 'INFO',
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
        'errors_file': {
            'level': 'WARNING',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'errors.log',
            'maxBytes': 5 * 1024 * 1024,
            'backupCount': 20,
            'formatter': 'detailed',
            'encoding': 'utf-8',
        },
        'auth_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'auth.log',
            'maxBytes': 5 * 1024 * 1024,
            'backupCount': 15,
            'formatter': 'detailed',
            'encoding': 'utf-8',
        },
        'gateway_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'gateway.log',
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 10,
            'formatter': 'detailed',
            'encoding': 'utf-8',
        },
        'agent_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'agent.log',
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 10,
            'formatter': 'detailed',
            'encoding': 'utf-8',
        },
        'general_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOGS_DIR / 'general.log',
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'formatter': 'detailed',
            'encoding': 'utf-8',
        },
    },
    'loggers': {
        # Who was let in, who was turned away, and why.
        'nexora_ai.auth': {
            'handlers': ['auth_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        # Every outbound call to HRM and ERP, and every breaker transition.
        'nexora_ai.gateway': {
            'handlers': ['gateway_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        # Provider calls, token counts, agent steps.
        'nexora_ai.agent': {
            'handlers': ['agent_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        'nexora_ai.errors': {
            'handlers': ['errors_file', 'console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'django': {
            'handlers': ['general_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        '': {
            'handlers': ['general_file', 'console'],
            'level': 'INFO',
        },
    },
}

# =============================================================================
# CONFIRMATION CARDS
# =============================================================================
# How long a proposed action stays clickable. Short on purpose: a leave preview
# is computed against a balance, and a balance moves. A button still live an
# hour later is one somebody clicks having forgotten what it was for, against
# figures that have since changed. Expiry is checked when the click arrives
# rather than by a sweeper, so this is exact rather than approximate.
PENDING_INTERACTION_TTL = _as_int(
    os.environ.get('PENDING_INTERACTION_TTL'), 30 * 60
)
