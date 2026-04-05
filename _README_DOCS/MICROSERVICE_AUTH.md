# Microservice Authentication — Agentic AI (Auth Consumer)

Agentic AI delegates all user authentication to HRM.  It has **no local user or
employee database**.  Every API request must carry a valid HRM JWT; user identity
and permissions are derived exclusively from the live token-validation response
(cached in Redis for performance).

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [Request Authentication Flow](#2-request-authentication-flow)
3. [AgenticAIUser — The In-Memory User Object](#3-agenticaiuser--the-in-memory-user-object)
4. [Service-to-Service Call to HRM](#4-service-to-service-call-to-hrm)
5. [Chat Endpoint Authentication](#5-chat-endpoint-authentication)
6. [Tool Calls on Behalf of the User](#6-tool-calls-on-behalf-of-the-user)
7. [Security Model](#7-security-model)
8. [Configuration Reference](#8-configuration-reference)
9. [Key Files](#9-key-files)

---

## 1. Architecture Overview

```
Frontend / Mobile App
        │
        │  Authorization: Bearer <HRM_JWT>
        ▼
┌──────────────────────────────────────────────────────────────┐
│                    Agentic AI  (Django)                      │
│                                                              │
│  HRMAuthenticationMiddleware                                 │
│    │                                                         │
│    │  POST /api/auth/service/validate-token/                 │
│    │  Headers: X-Service-Name:      agentic_ai               │
│    │           X-Service-Signature: <HMAC-SHA256>            │
│    │           X-Timestamp:         <unix_float>             │
│    ▼                                                         │
│  ┌──────────┐    cache hit   ┌──────────────────────────┐   │
│  │  Redis   │◀──────────────│   HRMAuthClient           │   │
│  │  Cache   │               │   key: agentic_ai_auth:   │   │
│  └──────────┘               │        sha256(token)      │   │
│                              └──────────────────────────┘   │
│                                          │                   │
│                                    cache miss                │
│                                          ▼                   │
│                              ┌────────────────────────┐     │
│                              │         HRM            │     │
│                              │  validates + returns   │     │
│                              │  user data dict        │     │
│                              └────────────────────────┘     │
│                                          │                   │
│                              AgenticAIUser(user_data)        │
│                              request.user  ◀─────────────    │
│                                                              │
│  ChatViewAPI  (IsAuthenticated)                              │
│    user_id  = request.user.id   ← from JWT, not request body│
│    token    = request.auth      ← forwarded to tool calls   │
└──────────────────────────────────────────────────────────────┘
```

> **Key difference from ERP:** there is no local employee snapshot database.
> All user identity data comes from the HRM token-validation response.
> When the AI tools need to act on behalf of a user (e.g. apply for leave via ERP),
> the original Bearer token is forwarded as `request.auth`.

---

## 2. Request Authentication Flow

```
Incoming  POST /api/nexora-ai/chat/
Header:   Authorization: Bearer <jwt>
          Content-Type:  application/json
Body:     { "user_message": "..." }

        │
        ▼
HRMAuthenticationMiddleware.process_request()
  ├─ Path in SKIP_PATHS (/admin/, /health/, /static/, …)?
  │     yes ──▶ skip
  ├─ Token present in Authorization header?
  │     no  ──▶ request.user = AnonymousUser()
  │
  └─ yes:
       HRMAuthClient.validate_token(token)
         ├─ Check Redis:  key = agentic_ai_auth:<sha256(token)>
         │    hit  ──▶ return cached dict
         │    miss ──▶ call HRM (steps below)
         │
         │   Build signed request:
         │     body      = {"token": "<jwt>"}
         │     timestamp = str(time.time())
         │     message   = f"agentic_ai:{timestamp}:{body}"
         │     signature = HMAC-SHA256(SERVICE_AUTH_SECRET, message)
         │
         │   POST HRM_AUTH_URL
         │     X-Service-Name:      agentic_ai
         │     X-Service-Signature: <hex>
         │     X-Timestamp:         <ts>
         │
         │   HRM validates:
         │     ✓ "agentic_ai" in ALLOWED_SERVICES
         │     ✓ |now − timestamp| < 300 s
         │     ✓ signature matches
         │     ✓ JWT valid, user active
         │     → returns user data dict
         │
         │   cache.set(key, user_data, AUTH_CACHE_TTL)
         ▼
       request.user = AgenticAIUser(user_data)
       request.auth_method = 'hrm_jwt'

        │
        ▼
DRF HRMJWTAuthentication (safety layer — same logic via DRF)
Returns: (AgenticAIUser, token)  stored as request.auth

        │
        ▼
ChatViewAPI — permission_classes=[IsAuthenticated]
  ✓ passes
```

---

## 3. AgenticAIUser — The In-Memory User Object

`AgenticAIUser` (defined in `authentication/models.py`) is **not a database model**.
It is a plain Python object created from the HRM response for the lifetime of
one request.

```python
class AgenticAIUser:
    # Identity (from HRM)
    id                   # HRM UUID (used as session user_id)
    pk                   # alias for id
    username             # HRM username / employee ID
    email
    employee_id          # business employee ID  e.g. "EMP001"
    company_reference_id
    location_reference_id

    # Status flags
    is_admin, is_blocked, is_verified
    is_active, is_staff, is_superuser

    # Authorization
    permissions          # list[str]  — codenames from HRM
    groups               # list[str]  — group names from HRM

    # Django interface
    is_authenticated = True
    is_anonymous     = False
```

**Useful in views and tools:**

```python
user = request.user   # AgenticAIUser

# Check permission
if user.has_perm('apply_leave'):
    ...

# Check group membership
if user.in_group('managers'):
    ...

# Access business context
employee_id        = user.employee_id
company_ref_id     = user.company_reference_id
```

---

## 4. Service-to-Service Call to HRM

`HRMAuthClient` (in `authentication/client.py`) handles the signed HTTP call:

```python
# Signature construction (happens automatically inside the client)
message   = f"{service_name}:{timestamp}:{json_body}"
signature = HMAC-SHA256(SERVICE_AUTH_SECRET, message).hexdigest()

# Headers sent to HRM
{
    "X-Service-Name":      "agentic_ai",
    "X-Service-Signature": "<hex>",
    "X-Timestamp":         "<unix_float>",
    "Content-Type":        "application/json",
    "User-Agent":          "agentic_ai-AuthClient/1.0"
}
```

**Cache key format:**
```
agentic_ai_auth:<sha256_hex_of_token>
```

Cache TTL is `AUTH_CACHE_TTL` seconds (default 300).
Removing a cached entry (e.g. after logout):

```python
HRMAuthClient.invalidate_token(token)
```

---

## 5. Chat Endpoint Authentication

`POST /api/nexora-ai/chat/`

```
Headers:
  Authorization: Bearer <HRM_JWT>    ← required
  Content-Type:  application/json

Body:
  { "user_message": "Can I take leave tomorrow?" }

Response (200):
  {
    "reply":      "Sure! I can apply for leave on your behalf...",
    "session_id": 42
  }

Response (401) — missing or invalid JWT:
  { "detail": "Authentication credentials were not provided." }
  { "detail": "Token is invalid or expired" }
```

**Important:** `user_id` is **not** accepted from the request body.
It is extracted from `request.user.id` (the HRM UUID) after JWT validation,
making it tamper-proof.  A caller cannot impersonate another user by sending
a different `user_id`.

---

## 6. Tool Calls on Behalf of the User

When the AI decides to call a tool (e.g. apply leave via ERP), the original
HRM JWT is forwarded as the `token` argument to `dispatch_tool()`:

```python
# In views.py
token  = request.auth          # the raw Bearer token from HRM
result = dispatch_tool(tool_name, args, user_id, token=token)
```

```python
# In tools.py
def take_leave(user_id: str, token: str, ...):
    headers = {"Authorization": f"Bearer {token}"}
    requests.post(ERP_LEAVE_URL, json=payload, headers=headers)
```

This means:
- The ERP service receives a request with the **user's own JWT** — not a service secret
- ERP validates the JWT against HRM as usual
- All leave records are created under the correct employee identity
- No separate user-impersonation mechanism is needed

---

## 7. Security Model

| Threat | Mitigation |
|--------|-----------|
| Unauthenticated chat requests | `permission_classes=[IsAuthenticated]` — returns 401 with no token |
| User spoofing via request body | `user_id` is derived from the JWT payload, never from the request body |
| Forged validate-token calls | HMAC-SHA256 signature + `agentic_ai` must be in HRM's `ALLOWED_SERVICES` |
| Replay attacks on service calls | `X-Timestamp` rejected if `|now − ts| > 300 s` |
| Stale cached user data | Redis TTL = 300 s; blocked accounts stop working within 5 minutes |
| Timing attacks | HMAC comparison uses `hmac.compare_digest()` |
| Token leakage in logs | Cache key is `sha256(token)` — raw token never stored in logs or cache keys |
| Man-in-the-middle | `verify=True` on outgoing requests; use HTTPS in production |

---

## 8. Configuration Reference

### `.env`

```ini
# Django
SECRET_KEY = '...'

# Microservice identity
SERVICE_NAME        = 'agentic_ai'
# Shared HMAC secret — must match HRM's SERVICE_AUTH_SECRET exactly
SERVICE_AUTH_SECRET = '<shared_secret>'
# Services allowed to call Agentic AI (currently none)
ALLOWED_SERVICES    = '[]'

# Auth client settings
AUTH_CACHE_TTL      = '300'    # seconds to cache a valid token result
AUTH_REQUEST_TIMEOUT = '85'    # seconds before HRM call times out

# HRM endpoints
HRM_DEV_API_BASE_URL  = 'http://127.0.0.1:8000/api/'
HRM_DEV_AUTH_URL      = 'http://127.0.0.1:8000/api/auth/service/validate-token/'
HRM_PROD_API_BASE_URL = 'https://hrm-api.tclinformatix.com/api/'
HRM_PROD_AUTH_URL     = 'https://hrm-api.tclinformatix.com/api/auth/service/validate-token/'

# LLM
OLLAMA_MODEL = 'qwen3:8b'
OLLAMA_URL   = 'http://localhost:11434/v1'
SYSTEM_PROMPT = '...'
```

### `settings/base.py` (key middleware & DRF config)

```python
INSTALLED_APPS = [
    ...
    'authentication',   # the HRM auth module
]

MIDDLEWARE = [
    ...
    'authentication.middleware.HRMAuthenticationMiddleware',
    'authentication.middleware.AuthenticationExceptionMiddleware',
]

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'authentication.drf_auth.HRMJWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',  # admin panel only
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
}
```

### `settings/dev.py` (HRM URLs loaded here)

```python
HRM_API_BASE_URL = os.environ.get('HRM_DEV_API_BASE_URL')
HRM_AUTH_URL     = os.environ.get('HRM_DEV_AUTH_URL')
```

---

## 9. Key Files

| File | Role |
|------|------|
| `authentication/models.py` | `AgenticAIUser` — in-memory user proxy, no database table |
| `authentication/client.py` | `HRMAuthClient` — HMAC signing, HTTP call to HRM, Redis caching |
| `authentication/drf_auth.py` | `HRMJWTAuthentication` — DRF authentication backend |
| `authentication/middleware.py` | `HRMAuthenticationMiddleware`, `AuthenticationExceptionMiddleware` |
| `nexora_ai/chat/views.py` | `ChatViewAPI` — `IsAuthenticated` enforced; `user_id` from JWT |
| `nexora_ai/chat/tools.py` | AI tool definitions; token forwarded for ERP/HRM calls |
| `system_manager/models.py` | `Session`, `Message` — conversation history keyed by HRM `user_id` |
| `agentic_ai/settings/base.py` | `INSTALLED_APPS`, `MIDDLEWARE`, `REST_FRAMEWORK`, service settings |
| `agentic_ai/settings/dev.py` | `HRM_AUTH_URL`, `HRM_API_BASE_URL`, database, Redis |
