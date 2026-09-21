"""What this person may do, and which data they may see.

The permission gate in :mod:`authentication.permissions` answers one yes/no
question: may this person open the assistant at all. That is the door. This
module answers the much larger question that starts *after* the door — which of
the assistant's abilities are this person's to use, and which companies and
locations any answer may cover.

It is a different question and it needs a different shape of answer. A gate can
ask HRM one thing and cache the boolean. An agent turn has to decide, before a
single token is generated, which tools to put in front of the model at all — and
that is a decision about the whole catalogue at once. Asking HRM once per tool
would be one HTTP call per ability per turn, growing every time somebody adds a
tool, which is precisely the direction the catalogue is going.

So HRM answers all of it in one call: :data:`SNAPSHOT_PATH`, which returns the
person's full permission map, their companies, their locations **with names**,
and HRM's global permission version. The snapshot is then cached the way
everything else in this service caches HRM:

    per-process LocalTTLCache   ~30s   a dict lookup
        |  miss
    Redis                       ~5min  one round trip, shared by every process
        |  miss
    HRM                                one signed HTTP call

Three properties this has that are worth stating, because each is a bug that
was available to be written instead:

**An unanswerable snapshot is not an empty snapshot.** Every other client in
this service has a graceful degradation that returns ``None`` and carries on.
This one must not. An empty permission map does not read as "we could not ask";
it reads as "you may do nothing", and the assistant would then tell a payroll
manager, in fluent and confident prose, that they lack access they hold. That
is the same class of lie this whole design exists to make impossible. So a
snapshot that cannot be produced raises :class:`AccessUnavailable`, and the
agent loop answers without tools and says why.

**The cache key carries HRM's permission version.** HRM bumps a global version
on every grant and revocation. Embedding it here means a permission change
anywhere in the suite retires every cached snapshot in this service within the
version cache's own short TTL, rather than at the end of a five-minute TTL —
which for a *revocation* is the difference that matters. The version is fetched
on the same call that produces the snapshot, so it costs nothing extra; what it
buys is that a stale snapshot is never silently reused after access changed.

**The grace copy can only repeat what HRM said.** Like the permission client
beside it, the last successful snapshot is kept under a longer key and reused,
marked ``degraded``, when HRM cannot be reached at all. ``degraded`` is not
decoration: the agent loop refuses irreversible actions while it is set, and
the assistant is told to say that its view of access may be out of date.
"""
import json
import logging

import requests
from django.conf import settings
from django.core.cache import cache

from .http_session import get_session
from .local_cache import LocalTTLCache
from .signing import signed_headers

logger = logging.getLogger('nexora_ai.auth')

SNAPSHOT_PATH = '/api/service_permission/permission-check/access-snapshot/'
VERSION_PATH = '/api/service_permission/permission-check/version/'

CACHE_PREFIX = 'nexora_ai_access:'
GRACE_PREFIX = 'nexora_ai_access_grace:'
VERSION_KEY = 'nexora_ai_perm_version'

#: How long this process trusts its own copy. This, not the Redis TTL, is the
#: real propagation delay for a revocation inside one worker.
LOCAL_TTL = 30
_local = LocalTTLCache(maxsize=2048, ttl=LOCAL_TTL)

#: How long HRM's permission version is trusted before it is re-read. Short,
#: because it is the thing that invalidates everything else.
VERSION_TTL = 30

#: How long a last-known snapshot stays usable while HRM is unreachable.
GRACE_TTL = 3600


class AccessUnavailable(Exception):
    """HRM could not be asked what this person may do.

    Never means "nothing". The difference matters enough to be a separate
    exception rather than an empty return: the caller has to be unable to
    mistake one for the other.
    """


class AccessSnapshot:
    """One person's authority, frozen at a moment.

    Deliberately immutable and deliberately dumb: it answers questions about
    what HRM said, and it decides nothing. Every decision that uses it lives in
    :mod:`agent.capabilities`, where it can be read in one place and tested.
    """

    __slots__ = (
        'username', 'user_id', 'employee_id', 'is_superuser',
        '_permissions', 'companies', 'locations', 'version', 'degraded',
    )

    def __init__(self, *, username='', user_id='', employee_id=None,
                 is_superuser=False, permissions=None, companies=(),
                 locations=(), version=None, degraded=False):
        self.username = username
        self.user_id = user_id
        self.employee_id = employee_id
        self.is_superuser = bool(is_superuser)
        # feature -> frozenset of action names. Normalised on the way in so
        # every lookup below is a set membership test rather than a scan.
        self._permissions = {
            str(feature): frozenset(str(a) for a in (actions or []))
            for feature, actions in (permissions or {}).items()
        }
        self.companies = tuple(companies or ())
        self.locations = tuple(locations or ())
        self.version = version
        self.degraded = bool(degraded)

    # -- what may they do -------------------------------------------------

    def has(self, feature, action='view'):
        """Does HRM say this person holds ``feature:action``?

        A superuser holds everything, which is what HRM's own
        ``check-permission`` answers for them without consulting a grant. Saying
        so here keeps the two from disagreeing.
        """
        if self.is_superuser:
            return True
        return action in self._permissions.get(feature, frozenset())

    def has_any(self, pairs):
        return any(self.has(feature, action) for feature, action in pairs)

    def has_all(self, pairs):
        return all(self.has(feature, action) for feature, action in pairs)

    @property
    def permission_count(self):
        return sum(len(actions) for actions in self._permissions.values())

    # -- what may they see ------------------------------------------------

    @property
    def company_ids(self):
        return [c['id'] for c in self.companies]

    @property
    def location_ids(self):
        return [loc['id'] for loc in self.locations]

    def locations_in(self, company_id):
        """Their locations within one company.

        Company matters here: a person with access to sites in two companies
        must not have one company's data filtered by the other's location ids,
        which would silently return nothing and read as "there is no data".
        """
        if company_id is None:
            return list(self.locations)
        return [loc for loc in self.locations
                if str(loc.get('company_id')) == str(company_id)]

    def may_see_location(self, location_id):
        return str(location_id) in {str(i) for i in self.location_ids}

    def location_name(self, location_id):
        for loc in self.locations:
            if str(loc['id']) == str(location_id):
                return loc.get('name') or str(location_id)
        return str(location_id)

    def location_names(self, location_ids=None):
        ids = self.location_ids if location_ids is None else location_ids
        return [self.location_name(i) for i in ids]

    def company_name(self, company_id):
        for company in self.companies:
            if str(company['id']) == str(company_id):
                return company.get('name') or str(company_id)
        return str(company_id)

    def __repr__(self):
        return (f'<AccessSnapshot {self.username} '
                f'{self.permission_count} permissions, '
                f'{len(self.locations)} locations'
                f'{", degraded" if self.degraded else ""}>')


def _identifier(user):
    """What to call this person when asking HRM about them.

    HRM's ``_resolve_user`` tries username, then employee id, then an *integer*
    pk — and its user pk is a UUID, so passing ``user.id`` raises inside the int
    conversion and resolves to nobody. This is the same trap
    :mod:`authentication.permission_client` documents, and it fails the same
    silent way: everyone denied, nothing logged that explains it.
    """
    return getattr(user, 'username', None) or getattr(user, 'employee_id', None)


def _permission_version():
    """HRM's global permission version, cached briefly.

    Read separately from the snapshot so it can invalidate the snapshot: a
    version baked into the snapshot it keys could never retire it. A version we
    cannot read is not fatal — the snapshot still has its own TTL — so this
    falls back to a constant rather than failing the turn.
    """
    version = cache.get(VERSION_KEY)
    if version is not None:
        return version

    base = (getattr(settings, 'HRM_BASE_URL', '') or '').rstrip('/')
    if not base:
        return 'unknown'

    body = '{}'
    headers = signed_headers(settings.SERVICE_AUTH_SECRET, settings.SERVICE_NAME, body)
    try:
        response = get_session().post(
            base + VERSION_PATH, headers=headers, data=body,
            timeout=getattr(settings, 'ACCESS_REQUEST_TIMEOUT', 6), verify=True,
        )
        if response.status_code == 200:
            version = str(response.json().get('version', 'unknown'))
        else:
            version = 'unknown'
    except (requests.exceptions.RequestException, ValueError):
        # Not an error worth a log line per turn: the snapshot's own TTL still
        # bounds staleness, and HRM being unreachable will be reported loudly
        # by the snapshot call that follows.
        version = 'unknown'

    cache.set(VERSION_KEY, version, VERSION_TTL)
    return version


def _cache_key(prefix, identifier, company_id, version):
    return f'{prefix}{identifier}:{company_id or "-"}:{version}'


def snapshot_for(user, user_token=None, refresh=False):
    """The caller's access snapshot.

    Raises :class:`AccessUnavailable` if HRM cannot be asked and no usable
    grace copy exists. It does not return an empty snapshot, ever — see the
    module docstring for why that distinction is the whole point.
    """
    identifier = _identifier(user)
    if not identifier:
        # Nothing HRM could resolve. A bug in whatever built the user object,
        # not a permission state, so it must not be reported as "no access".
        raise AccessUnavailable('No username or employee id to ask HRM about')

    company_id = getattr(user, 'company_reference_id', None)
    version = _permission_version()
    key = _cache_key(CACHE_PREFIX, identifier, company_id, version)
    grace_key = _cache_key(GRACE_PREFIX, identifier, company_id, 'any')

    if not refresh:
        cached = _local.get(key)
        if cached is not None:
            return cached

        payload = cache.get(key)
        if payload is not None:
            snapshot = _build(payload)
            _local.set(key, snapshot, LOCAL_TTL)
            return snapshot

    try:
        payload = _ask_hrm(identifier, company_id)
    except AccessUnavailable:
        last_known = cache.get(grace_key)
        if last_known is None:
            raise
        logger.warning(
            "HRM unreachable for %s's access snapshot; using its last answer",
            identifier,
        )
        return _build(last_known, degraded=True)

    ttl = getattr(settings, 'ACCESS_CACHE_TTL', 300)
    cache.set(key, payload, ttl)
    # Under 'any' rather than the version, so a version bump does not also
    # throw away the fallback that exists for HRM being *down*.
    cache.set(grace_key, payload, GRACE_TTL)

    snapshot = _build(payload)
    _local.set(key, snapshot, min(ttl, LOCAL_TTL))
    return snapshot


def _ask_hrm(identifier, company_id):
    base = (getattr(settings, 'HRM_BASE_URL', '') or '').rstrip('/')
    if not base:
        raise AccessUnavailable('HRM_BASE_URL is not configured')

    # Serialised once: these exact bytes are both signed and sent. Re-dumping
    # the same dict can reorder keys and invalidate the signature.
    body = json.dumps({'user_id': identifier, 'company_id': company_id})
    headers = signed_headers(settings.SERVICE_AUTH_SECRET, settings.SERVICE_NAME, body)
    timeout = getattr(settings, 'ACCESS_REQUEST_TIMEOUT', 6)

    try:
        response = get_session().post(
            base + SNAPSHOT_PATH, headers=headers, data=body,
            timeout=timeout, verify=True,
        )
    except requests.exceptions.Timeout:
        raise AccessUnavailable('HRM timed out')
    except requests.exceptions.RequestException as exc:
        logger.error("HRM access snapshot unreachable: %s", exc)
        raise AccessUnavailable('HRM is unreachable')

    if response.status_code == 404:
        # HRM does not know this user. A real answer, but not one that can be
        # turned into a permission set -- and an employee record that has just
        # been created is the usual cause, so it must not be cached as
        # "no access" the way a boolean check can be.
        raise AccessUnavailable(f'HRM has no record for {identifier}')

    if response.status_code != 200:
        logger.error("HRM access snapshot returned %s: %s",
                     response.status_code, response.text[:200])
        raise AccessUnavailable('HRM could not answer')

    try:
        payload = response.json()
    except ValueError:
        raise AccessUnavailable('HRM returned an unreadable access snapshot')

    if not isinstance(payload, dict) or 'permissions' not in payload:
        # Absent is not empty. A body we cannot read must never be cached as a
        # person holding nothing.
        logger.error("HRM access snapshot missing 'permissions': %r", payload)
        raise AccessUnavailable('HRM returned an incomplete access snapshot')

    return payload


def _build(payload, degraded=False):
    return AccessSnapshot(
        username=payload.get('user') or '',
        user_id=payload.get('user_id') or '',
        employee_id=payload.get('employee_id'),
        is_superuser=payload.get('is_superuser', False),
        permissions=payload.get('permissions') or {},
        companies=payload.get('companies') or (),
        locations=payload.get('locations') or (),
        version=payload.get('version'),
        degraded=degraded,
    )


def forget(user):
    """Drop a cached snapshot. For tests, and for a grant that must land now."""
    identifier = _identifier(user)
    company_id = getattr(user, 'company_reference_id', None)
    for version in {_permission_version(), 'unknown'}:
        key = _cache_key(CACHE_PREFIX, identifier, company_id, version)
        _local.delete(key)
        cache.delete(key)
    cache.delete(_cache_key(GRACE_PREFIX, identifier, company_id, 'any'))
    cache.delete(VERSION_KEY)
