"""Who the assistant is talking to.

A token validation says *which* person is calling -- their id, username, employee
id, company. It does not say their name, their job title or their department,
and an assistant that cannot say "Hi Farhan" or understand "my department"
feels like a search box with a chat skin.

Those facts belong to HRM, like every other identity fact in this suite, so
they are fetched from HRM's ``get-user-details`` endpoint **with the caller's
own token**. That choice is doing real work:

* It is the one profile endpoint an ordinary employee is allowed to call about
  themselves. Resolving a designation id to a title through
  ``company-designation`` needs the ``designation:view`` permission, which most
  employees do not hold -- the assistant would know the job titles only of the
  people who administer job titles.
* Because it is the caller's own token, this service cannot use it to read a
  profile that the caller could not read themselves. There is no path here to
  "look up my colleague".

The cost of asking is the whole design problem. A profile is read on the way
into every generation, and a generation happens several times a minute per
active user, so the layering is the same one token validation and permission
checks use -- and the TTLs are much longer, because a job title changes a few
times in a career and a token is revoked in a day:

    per-process LocalTTLCache   ~60s    a dict lookup
        |  miss
    Redis                       ~6h     one round trip, shared by all processes
        |  miss
    HRM                                 one signed HTTP call, tightly timed out

Two things this deliberately does *not* do:

**It does not store a profile in the database.** There is no user table here
and there is not about to be one by the back door; a cached copy that expires
is a cache, a row that does not is a second source of truth that goes stale the
day someone is promoted.

**It does not fail a reply.** Every failure path returns ``None`` and the
assistant answers without the extra context. A person waiting on an answer must
never wait on, or be refused by, a call made purely to make the greeting nicer.
"""
import logging

from django.conf import settings
from django.core.cache import cache

from service_gateway.client import ServiceError
from service_gateway.hrm import hrm

from .local_cache import LocalTTLCache

logger = logging.getLogger('nexora_ai.auth')

PROFILE_PATH = '/api/auth/get-user-details/'

CACHE_PREFIX = 'nexora_ai_profile:'

# Short, like the other local caches: this is the window in which a process
# that has already seen someone keeps showing their old job title after a
# transfer. Minutes of staleness in a greeting is not a correctness problem;
# the shared Redis copy below is what actually saves the round trips.
LOCAL_PROFILE_CACHE_TTL = 60
_local_profile_cache = LocalTTLCache(maxsize=2048, ttl=LOCAL_PROFILE_CACHE_TTL)

# Cached under the same key as a real profile, so "HRM has nothing useful for
# this person" is remembered rather than rediscovered on every single turn.
# A superuser with no employee record, or an account HRM 500s on, would
# otherwise pay the full timeout for every message they ever send.
_NOTHING = {'__nothing__': True}


#: Every field here is rendered into a system prompt, and a person's name and
#: job title are text *they or their HR administrator typed*. Collapsing
#: whitespace is therefore not tidiness: it is what stops a value containing
#: newlines from forging extra lines in that block, and the length cap is what
#: stops one from becoming a paragraph of instructions.
MAX_FIELD_CHARS = 120


def _text(value):
    """A trimmed, single-line, bounded string. HRM returns ``None`` and ``""`` both."""
    if value is None:
        return ''
    return ' '.join(str(value).split())[:MAX_FIELD_CHARS]


class HRMProfileClient:
    """Fetches, trims and caches one person's profile."""

    #: What is kept out of the payload HRM returns, and why it is an allowlist
    #: rather than a blocklist: everything here ends up in a model prompt, so
    #: the question for each field is "would this help answer a question about
    #: work", not "is there any harm in it". Date of birth, blood group, gender
    #: and personal phone numbers are all in the response and none of them pass
    #: that test -- they would be paid for in tokens on every turn, sent to
    #: whatever model is configured, and occasionally repeated back to someone
    #: who did not ask.
    KEEP = (
        'full_name', 'first_name', 'employee_id', 'designation',
        'department', 'company', 'joined_on', 'employment_status',
    )

    @staticmethod
    def cache_key(user_id):
        return f'{CACHE_PREFIX}{user_id}'

    @classmethod
    def for_user(cls, user, user_token=None):
        """This person's profile, or ``None`` if there isn't a useful one.

        Never raises. Every failure is a ``None`` and a log line.
        """
        user_id = getattr(user, 'id', None)
        if not user_id:
            return None

        key = cls.cache_key(user_id)

        cached = _local_profile_cache.get(key)
        if cached is not None:
            return None if cached is _NOTHING or cached == _NOTHING else dict(cached)

        cached = cache.get(key)
        if cached is not None:
            _local_profile_cache.set(key, cached, LOCAL_PROFILE_CACHE_TTL)
            return None if cached == _NOTHING else dict(cached)

        if not user_token:
            # Nothing to ask with. Not cached as a miss: the next request from
            # this person very likely does carry their token, and remembering
            # "no profile" here would suppress it for hours.
            return None

        profile = cls._ask_hrm(user, user_token)

        if profile:
            ttl = getattr(settings, 'USER_PROFILE_CACHE_TTL', 6 * 3600)
            cache.set(key, profile, ttl)
            _local_profile_cache.set(key, profile, LOCAL_PROFILE_CACHE_TTL)
            return dict(profile)

        miss_ttl = getattr(settings, 'USER_PROFILE_MISS_TTL', 600)
        cache.set(key, _NOTHING, miss_ttl)
        _local_profile_cache.set(key, _NOTHING, min(miss_ttl, LOCAL_PROFILE_CACHE_TTL))
        return None

    @classmethod
    def _ask_hrm(cls, user, user_token):
        """One signed GET, carrying the person's own token. Never raises."""
        try:
            payload = hrm.get(
                PROFILE_PATH,
                user_token=user_token,
                timeout=getattr(settings, 'USER_PROFILE_REQUEST_TIMEOUT', 4),
                # No retries. This call can happen with a reply half-assembled
                # and someone watching a cursor blink; the gateway's default of
                # two retries with backoff would turn a 4-second ceiling into
                # nearly 13 for a lookup whose entire purpose is a nicer
                # greeting. One try, or do without.
                retries=0,
            )
        except ServiceError as exc:
            # Includes the breaker being open, HRM being down, and HRM raising
            # on a user with no employee record. None of them is worth an
            # exception here -- the caller is producing a chat reply.
            logger.info(
                "No HRM profile for %s: %s", getattr(user, 'username', '?'), exc
            )
            return None
        except Exception:
            logger.warning(
                "HRM profile lookup failed for %s",
                getattr(user, 'username', '?'), exc_info=True,
            )
            return None

        return cls.parse(payload)

    @classmethod
    def parse(cls, payload):
        """The handful of fields worth carrying, or ``None``.

        HRM answers this endpoint in two shapes: an employee gets
        ``{'user_information': {...}}``, and a superuser -- who has no employee
        record -- gets ``{'user': {...}, 'super_user': true}``. The second
        carries nothing this module wants, so it is a miss rather than a
        half-filled profile.
        """
        if not isinstance(payload, dict):
            return None

        information = payload.get('user_information')
        if not isinstance(information, dict):
            return None

        full_name = _text(information.get('employee_full_name'))
        first_name = _text(information.get('employee_first_name'))
        if not full_name:
            full_name = ' '.join(
                part for part in (
                    first_name,
                    _text(information.get('employee_last_name')),
                ) if part
            )

        profile = {
            'full_name': full_name,
            'first_name': first_name or full_name.split(' ')[0],
            'employee_id': _text(information.get('employee_id')),
            # Added to HRM's serializer alongside the ids it already sent. An
            # older HRM returns only the ids, and then these are blank -- which
            # is why every field is rendered conditionally downstream rather
            # than assumed present.
            'designation': _text(information.get('designation_title')),
            'department': _text(information.get('department_name')),
            'company': _text(information.get('company_name')),
            'joined_on': _text(information.get('employee_joining_date')),
            'employment_status': _text(information.get('employee_status')),
        }

        profile = {k: v for k, v in profile.items() if v and k in cls.KEEP}
        return profile or None

    @classmethod
    def forget(cls, user_id):
        """Drop a cached profile. For tests, and for a transfer that must land now."""
        key = cls.cache_key(user_id)
        _local_profile_cache.delete(key)
        cache.delete(key)


def profile_for(user, user_token=None):
    """Convenience wrapper -- the only thing most callers need."""
    return HRMProfileClient.for_user(user, user_token=user_token)


def is_cached(user):
    """Whether a lookup would be answered without calling HRM.

    Used to decide whether warming is worth queueing, so that opening the panel
    does not enqueue a task per page view for a profile that is already there.
    """
    user_id = getattr(user, 'id', None)
    if not user_id:
        return True
    key = HRMProfileClient.cache_key(user_id)
    return _local_profile_cache.get(key) is not None or cache.get(key) is not None
